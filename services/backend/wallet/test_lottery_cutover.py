from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from engagement import services
from engagement.models import (
    LotteryBatch, LotteryCampaign, LotteryDraw, LotteryPrize, MemberProfile, PointFundingLot, PointLedger, RewardClaim, RewardItem,
)
from engagement.services import change_points
from orders.tests.factories import make_console_user, make_user
from stores.context import store_context
from stores.db import transaction
from stores.models import StoreDomain
from wallet.models import Transaction, Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class LotteryCutoverTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    url = '/api/club/lottery/'

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club']))

    def seed(self, store, host, *, points=30_000):
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        with store_context(store), transaction.atomic():
            WalletBookWriteGate.objects.get_or_create(pk=1)
            user = make_user()
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            member = MemberProfile.objects.create(account=account)
            change_points(member, points, f'lottery-cutover:{account.pk}', 'MANUAL', '隔离测试积分')
            campaign = LotteryCampaign.objects.create(pk=77001, name='本店余额奖池', point_cost=100, enabled=True)
            prize = RewardItem.objects.create(code='wallet-cutover-award', name='本店余额奖励', kind='BALANCE',
                                              balance_amount=13, stock=3, is_active=True, in_shop=False)
            LotteryPrize.objects.create(campaign=campaign, reward=prize, probability=10000)
            token, _ = issue_account_tokens(account)
            return account, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def test_shop_redemption_waits_for_wallet_resume_and_replays_without_writing(self):
        owner, client = self.seed(self.left, 'sl.esports.club')
        other, other_client = self.seed(self.right, 'xa.esports.club')
        url = '/api/club/redeem/'
        body = {'reward_id': 77002, 'client_request_id': 'shop-wallet-cutover', 'expected_point_cost': 10}
        for store in (self.left, self.right):
            with store_context(store):
                RewardItem.objects.create(pk=body['reward_id'], code='cutover-shop-stock', name='本店兑换实物',
                    kind='PHYSICAL', point_cost=10, stock=2, is_active=True, in_shop=True)
        with store_context(self.left):
            wallet = get_wallet(account=owner)
            Wallet.objects.filter(pk=wallet.pk).update(account_id=None)
            wallet.refresh_from_db()
            stamp = wallet.updated_at
            ledger_count = PointLedger.objects.count()
            self.assertTrue(pause_wallet_writes('shop-legacy-wallet'))
            paused = client.post(url, body, format='json')
            self.assertEqual((paused.status_code, paused.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
            wallet.refresh_from_db()
            self.assertEqual((wallet.account_id, wallet.updated_at, wallet.balance), (None, stamp, 0))
            self.assertEqual(MemberProfile.objects.get(account=owner).points_balance, 30_000)
            self.assertEqual(RewardItem.objects.get(pk=body['reward_id']).stock, 2)
            self.assertEqual(PointLedger.objects.count(), ledger_count)
            self.assertFalse(RewardClaim.objects.filter(account=owner).exists())

        with store_context(self.right):
            available = other_client.post(url, body, format='json')
            self.assertEqual(available.status_code, 200, available.data)
            self.assertEqual(MemberProfile.objects.get(account=other).points_balance, 29_000)

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('shop-legacy-wallet', expected_coin_units=10))
            missing = client.post(url, {**body, 'reward_id': 77003, 'client_request_id': 'shop-missing'}, format='json')
            self.assertEqual(missing.status_code, 404, missing.data)
            completed = client.post(url, body, format='json')
            self.assertEqual(completed.status_code, 200, completed.data)
            wallet.refresh_from_db()
            self.assertEqual(wallet.account_id, owner.pk)
            self.assertTrue(pause_wallet_writes('shop-receipt-only'))
            replay = client.post(url, body, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.data['data'], completed.data['data'])
            conflict = client.post(url, {**body, 'expected_point_cost': 11}, format='json')
            self.assertEqual((conflict.status_code, conflict.data.get('errorCode')),
                             (409, 'REQUEST_ID_CONFLICT'), conflict.data)
            wrong_reward = client.post(url, {**body, 'reward_id': 77003}, format='json')
            self.assertEqual((wrong_reward.status_code, wrong_reward.data.get('errorCode')),
                             (409, 'REQUEST_ID_CONFLICT'), wrong_reward.data)
            self.assertEqual(RewardClaim.objects.filter(account=owner).count(), 1)
            self.assertEqual(RewardItem.objects.get(pk=body['reward_id']).stock, 1)
            self.assertEqual(PointLedger.objects.count(), ledger_count + 1)
            self.assertEqual(MemberProfile.objects.get(account=owner).points_balance, 29_000)

    def test_staff_claim_processing_waits_for_cutover_and_checks_the_original_point_return(self):
        owner, boss = self.seed(self.left, 'sl.esports.club')
        with store_context(self.left):
            officer = make_console_user(['engagement:fulfill'])
            actor = get_or_create_account_for_legacy_user(officer)
            officer.admin_membership.account = actor
            officer.admin_membership.save(update_fields=['account'])
            staff = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(actor)[0])
            reward = RewardItem.objects.create(code='cutover-claim', name='原兑换实物', kind='PHYSICAL',
                                               point_cost=10, stock=1, is_active=True, in_shop=True)
            redeemed = boss.post('/api/club/redeem/', {'reward_id': reward.pk, 'client_request_id': 'cutover-claim'}, format='json')
            self.assertEqual(redeemed.status_code, 200, redeemed.data)
            claim = RewardClaim.objects.get(pk=redeemed.data['data']['id'])
            path = f'/api/admin/club-claims/{claim.pk}/process/'
            cancel = {'status': 'CANCELLED', 'expected_status': 'PENDING', 'note': '隔离测试，原实物缺货'}
            returned = PointLedger.objects.filter(account=owner, event_key=f'claim:{claim.pk}:return')

            self.assertTrue(pause_wallet_writes('process-claim-cutover'))
            for state in ('FULFILLING', 'COMPLETED', 'CANCELLED'):
                with self.subTest(state=state):
                    pending = staff.post(path, {**cancel, 'status': state}, format='json')
                    self.assertEqual((pending.status_code, pending.data.get('errorCode')),
                                     (503, 'WALLET_BOOK_WRITE_PAUSED'), pending.data)
            claim.refresh_from_db()
            reward.refresh_from_db()
            self.assertEqual((claim.status, reward.stock, reward.redeemed_count), ('PENDING', 0, 1))
            self.assertEqual(MemberProfile.objects.get(account=owner).points_balance, 29_000)
            self.assertFalse(returned.exists())

            self.assertTrue(convert_live_wallets(pause_request_id='process-claim-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('process-claim-cutover', expected_coin_units=100))
            with transaction.atomic():
                PointLedger.objects.create(account=owner, event_key=f'claim:{claim.pk}:return', kind='RETURN',
                    amount=1000, balance_after=30_000, remark='隔离矛盾凭证', operator=actor)
                unknown = staff.post(path, cancel, format='json')
                self.assertEqual((unknown.status_code, unknown.data.get('errorCode')),
                                 (409, 'CLAIM_RECEIPT_REVIEW'), unknown.data)
                claim.refresh_from_db()
                reward.refresh_from_db()
                self.assertEqual((claim.status, reward.stock, reward.redeemed_count), ('PENDING', 0, 1))
                transaction.set_rollback(True)
            completed = staff.post(path, cancel, format='json')
            self.assertEqual(completed.status_code, 200, completed.data)
            self.assertTrue(completed.data['data']['points_returned'])

            self.assertTrue(pause_wallet_writes('process-claim-replay'))
            repeat = staff.post(path, cancel, format='json')
            self.assertEqual(repeat.status_code, 200, repeat.data)
            self.assertEqual(repeat.data['data'], completed.data['data'])
            reward.refresh_from_db()
            self.assertEqual((reward.stock, reward.redeemed_count), (1, 0))
            self.assertEqual(MemberProfile.objects.get(account=owner).points_balance, 30_000)
            self.assertEqual(list(returned.values_list('kind', 'amount', 'operator_id')), [('RETURN', 1000, actor.pk)])
            for paused in (True, False):
                if not paused:
                    self.assertTrue(resume_wallet_writes('process-claim-replay', expected_coin_units=100))
                conflict = staff.post(path, {**cancel, 'expected_status': 'CANCELLED', 'note': '其他处理说明'}, format='json')
                self.assertEqual((conflict.status_code, conflict.data.get('errorCode')),
                                 (409, 'CLAIM_STATUS_CHANGED'), conflict.data)
                with self.subTest(paused=paused), transaction.atomic():
                    returned.update(amount=999)
                    unknown = staff.post(path, cancel, format='json')
                    self.assertEqual((unknown.status_code, unknown.data.get('errorCode')),
                                     (409, 'CLAIM_RECEIPT_REVIEW'), unknown.data)
                    transaction.set_rollback(True)

    def test_shop_redemption_read_missed_before_pause_recovers_the_committed_request(self):
        owner, client = self.seed(self.left, 'sl.esports.club')
        with store_context(self.left):
            reward = RewardItem.objects.create(code='cutover-shop-race', name='本店兑换实物', kind='PHYSICAL',
                                               point_cost=10, stock=2, is_active=True, in_shop=True)
        url = '/api/club/redeem/'
        body = {'reward_id': reward.pk, 'client_request_id': 'shop-wallet-pause-race'}
        missed, release = Event(), Event()
        find_original = services._existing_redemption

        def read_original(*args, **kwargs):
            result = find_original(*args, **kwargs)
            if result is None and current_thread().name.startswith('shop-pausing'):
                missed.set()
                if not release.wait(10):
                    raise TimeoutError('等待原兑换提交超时')
            return result

        def retry():
            close_old_connections()
            try:
                pending = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=client.defaults['HTTP_AUTHORIZATION'])
                return pending.post(url, body, format='json')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='shop-pausing') as workers, \
                patch.object(services, '_existing_redemption', side_effect=read_original):
            pending = workers.submit(retry)
            try:
                self.assertTrue(missed.wait(10), '先开始的请求没有读到空的原兑换')
                committed = client.post(url, body, format='json')
                self.assertEqual(committed.status_code, 200, committed.data)
                with store_context(self.left):
                    self.assertTrue(pause_wallet_writes('shop-race-pause'))
            finally:
                release.set()
            replay = pending.result(timeout=10)
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data, committed.data)
        with store_context(self.left):
            self.assertEqual(RewardClaim.objects.filter(account=owner).count(), 1)
            self.assertEqual(PointLedger.objects.filter(account=owner, kind='REDEMPTION').count(), 1)
            self.assertEqual(RewardItem.objects.get(pk=reward.pk).stock, 1)

    def test_balance_awards_wait_for_resume_and_original_draw_replays_in_its_unit(self):
        owner, client = self.seed(self.left, 'sl.esports.club')
        other, other_client = self.seed(self.right, 'xa.esports.club')
        first = {'campaign_id': 77001, 'version': 1, 'client_request_id': 'lottery-cutover-old'}
        second = {**first, 'client_request_id': 'lottery-cutover-next'}

        with store_context(self.left):
            initial = client.post(self.url, first, format='json')
            self.assertEqual(initial.status_code, 200, initial.data)
            original = RewardClaim.objects.get(account=owner)
            old_tx = original.balance_transaction
            self.assertEqual((old_tx.amount, old_tx.coin_units_per_coin), (13, 10))
            # Before the relation was added, the original transaction carried the claim number in the ledger description.
            RewardClaim.objects.filter(pk=original.pk).update(balance_transaction=None)
            self.assertTrue(pause_wallet_writes('lottery-balance-cutover'))
            self.assertTrue(convert_live_wallets(pause_request_id='lottery-balance-cutover')['changed'])
            blocked = client.post(self.url, second, format='json')
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            self.assertEqual((get_wallet(account=owner).balance, LotteryBatch.objects.count(), LotteryDraw.objects.count()), (130, 1, 1))
            self.assertEqual(MemberProfile.objects.get(account=owner).points_balance, 20_000)
            self.assertEqual(RewardItem.objects.get(code='wallet-cutover-award').stock, 2)
            self.assertEqual(client.post(self.url, first, format='json').data['data']['claim'], initial.data['data']['claim'])
            changed = client.post(self.url, {**first, 'count': 10}, format='json')
            self.assertEqual((changed.status_code, changed.data.get('errorCode')), (409, 'REQUEST_ID_CONFLICT'), changed.data)
            cost = PointLedger.objects.filter(event_key=original.event_key)
            cost.update(kind='MANUAL')
            wrong_cost = client.post(self.url, first, format='json')
            self.assertEqual((wrong_cost.status_code, wrong_cost.data.get('errorCode')), (409, 'LOTTERY_RECEIPT_REVIEW'))
            cost.update(kind='LOTTERY_COST')
            Transaction.objects.filter(pk=old_tx.pk).update(remark='损坏的原抽奖凭证')
            conflict = client.post(self.url, first, format='json')
            self.assertEqual((conflict.status_code, conflict.data.get('errorCode')), (409, 'LOTTERY_RECEIPT_REVIEW'), conflict.data)
            Transaction.objects.filter(pk=old_tx.pk).update(remark=old_tx.remark)
            original_batch = LotteryBatch.objects.get(account=owner)
            LotteryBatch.objects.filter(pk=original_batch.pk).update(event_key=f'isolated:{original_batch.event_key}')
            LotteryDraw.objects.filter(claim=original).update(batch=None)
            unbatched = client.post(self.url, first, format='json')
            self.assertEqual(unbatched.status_code, 200, unbatched.data)
            self.assertIsNone(unbatched.data['data']['batch_id'])
            self.assertEqual(unbatched.data['data']['claim'], initial.data['data']['claim'])
            original.refresh_from_db()
            old_tx.refresh_from_db()
            self.assertIsNone(original.balance_transaction_id)
            self.assertEqual((old_tx.amount, old_tx.coin_units_per_coin), (13, 10))

        with store_context(self.right):
            success = other_client.post(self.url, second, format='json')
            self.assertEqual(success.status_code, 200, success.data)
            self.assertEqual((get_wallet(account=other).balance, RewardClaim.objects.get(account=other).balance_transaction.amount), (13, 13))

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('lottery-balance-cutover', expected_coin_units=100))
            gained = client.post(self.url, second, format='json')
            self.assertEqual(gained.status_code, 200, gained.data)
            self.assertEqual((gained.data['data']['claim']['balance_amount'], gained.data['data']['claim']['coin_units_per_coin']), (130, 100))
            fresh = RewardClaim.objects.filter(account=owner).exclude(pk=original.pk).get()
            self.assertEqual((fresh.balance_transaction.amount, fresh.balance_transaction.coin_units_per_coin), (130, 100))
            self.assertEqual((get_wallet(account=owner).balance, MemberProfile.objects.get(account=owner).points_balance), (260, 10_000))
            lot = PointFundingLot.objects.get(source_key=f'reward-claim:{fresh.pk}')
            self.assertEqual((lot.kind, lot.remaining, lot.coin_units_per_coin), ('GIFT', 130, 100))
            # Apply a real authorized debit. It uses the old gift lot before the new one.
            officer = make_console_user(['wallet:adjust'])
            actor = get_or_create_account_for_legacy_user(officer)
            officer.admin_membership.account = actor
            officer.admin_membership.save(update_fields=['account'])
            wallet = get_wallet(account=owner)
            staff = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(actor)[0])
            adjusted = staff.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {
                'amount': -130, 'coin_units_per_coin': 100, 'balance_kind': 'GIFT',
                'remark': '隔离抽奖余额冲减', 'client_request_id': 'lottery-cutover-spent',
            }, format='json')
            self.assertEqual(adjusted.data['code'], 0, adjusted.data)
            old_lot = PointFundingLot.objects.get(source_key=f'reward-claim:{original.pk}')
            self.assertEqual((old_lot.remaining, get_wallet(account=owner).balance), (0, 130))
            self.assertTrue(pause_wallet_writes('lottery-balance-replay'))
            consumed = client.post(self.url, first, format='json')
            self.assertEqual(consumed.data['data']['claim'], initial.data['data']['claim'])
            replay = client.post(self.url, second, format='json')
            self.assertEqual(replay.data['data']['claim'], gained.data['data']['claim'])
            self.assertEqual(Transaction.objects.filter(wallet__account=owner, tx_type='GIFT').count(), 2)
            with transaction.atomic():
                Transaction.objects.create(wallet=wallet, tx_type='ADJUST', status='SUCCESS', coin_units_per_coin=100,
                    amount=-130, balance_before=130, balance_after=0, reversal_of=fresh.balance_transaction)
                reversed_credit = client.post(self.url, second, format='json')
                self.assertEqual((reversed_credit.status_code, reversed_credit.data.get('errorCode')),
                                 (409, 'LOTTERY_RECEIPT_REVIEW'), reversed_credit.data)
                transaction.set_rollback(True)
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=131)
            invalid = client.post(self.url, second, format='json')
            self.assertEqual((invalid.status_code, invalid.data.get('errorCode')), (409, 'LOTTERY_RECEIPT_REVIEW'), invalid.data)

    def test_staff_prize_edit_after_cutover_changes_only_new_draws(self):
        owner, client = self.seed(self.left, 'sl.esports.club')
        other, other_client = self.seed(self.right, 'xa.esports.club')
        old = {'campaign_id': 77001, 'version': 1, 'client_request_id': 'prize-config-original'}
        original = client.post(self.url, old, format='json')
        self.assertEqual(original.status_code, 200, original.data)
        with store_context(self.left):
            prize = RewardItem.objects.get(code='wallet-cutover-award')
            extra = RewardItem.objects.create(code='prize-config-extra', name='备用奖品', kind='PHYSICAL',
                                             is_active=True, in_shop=False)
            draft_target = RewardItem.objects.create(code='prize-config-draft-target', name='待配置保底奖品',
                kind='PHYSICAL', is_active=True, in_shop=False)
            user = make_console_user(['engagement:view', 'engagement:edit'])
            actor = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = actor
            user.admin_membership.save(update_fields=['account'])
            admin = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(actor)[0])
            self.assertTrue(pause_wallet_writes('prize-config-cutover'))
            self.assertTrue(convert_live_wallets(pause_request_id='prize-config-cutover')['changed'])
        path = f'/api/admin/club-rewards/{prize.pk}/'
        pool_path = '/api/admin/lotteries/77001/configure/'
        terms = {'balance_amount': 270, 'coin_units_per_coin': 100}
        pool = {'version': 1, 'enabled': False, 'pity_target_reward': draft_target.pk,
                'prizes': [{'reward': prize.pk, 'probability': 10000},
                                                          {'reward': extra.pk, 'probability': 0}]}
        self.assertEqual(admin.get(path).data['data']['balance_amount'], 130)
        for refused in (admin.patch(path, terms, format='json'), admin.post(pool_path, pool, format='json')):
            self.assertEqual((refused.status_code, refused.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'))
        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('prize-config-cutover', expected_coin_units=100))
        active = admin.patch(path, terms, format='json')
        self.assertEqual(active.status_code, 400, active.data)
        locked = []

        def capture_prize_locks(execute, sql, params, many, context):
            if 'engagement_rewarditem' in sql and sql.endswith('FOR UPDATE'):
                locked.append(set(params))
            return execute(sql, params, many, context)

        with connections[self.left.database_alias].execute_wrapper(capture_prize_locks):
            disabled = admin.post(pool_path, pool, format='json')
        self.assertEqual(disabled.status_code, 200, disabled.data)
        self.assertIn({extra.pk, prize.pk, draft_target.pk}, locked)
        stale = admin.patch(path, {'balance_amount': 27}, format='json')
        self.assertEqual((stale.status_code, stale.data.get('errorCode')), (409, 'WALLET_UNIT_CHANGED'))
        edited = admin.patch(path, terms, format='json')
        self.assertEqual((edited.status_code, edited.data['data']['balance_amount']), (200, 270))
        enabled = admin.post(pool_path, {**pool, 'enabled': True, 'pity_target_reward': None,
                                        'version': disabled.data['data']['version']}, format='json')
        self.assertEqual(enabled.status_code, 200, enabled.data)
        current = client.post(self.url, {**old, 'version': enabled.data['data']['version'],
                                        'client_request_id': 'prize-config-new'}, format='json')
        self.assertEqual(current.status_code, 200, current.data)
        self.assertEqual(current.data['data']['claim']['balance_amount'], 270)
        self.assertEqual(client.post(self.url, old, format='json').data['data']['claim'], original.data['data']['claim'])
        with store_context(self.left):
            self.assertEqual(RewardItem.objects.get(pk=prize.pk).balance_amount, 27)
            self.assertEqual(get_wallet(account=owner).balance, 400)
            self.assertEqual(list(RewardClaim.objects.filter(account=owner).order_by('pk').values_list(
                'balance_amount', 'balance_transaction__amount', 'balance_transaction__coin_units_per_coin')),
                [(13, 13, 10), (27, 270, 100)])
        unchanged = other_client.post(self.url, old, format='json')
        self.assertEqual(unchanged.status_code, 200, unchanged.data)
        with store_context(self.right):
            self.assertEqual(get_wallet(account=other).balance, 13)
            self.assertEqual(RewardItem.objects.get(code=prize.code).balance_amount, 13)

    def test_request_missed_before_pause_recovers_the_draw_committed_by_the_other_request(self):
        owner, client = self.seed(self.left, 'sl.esports.club')
        body = {'campaign_id': 77001, 'version': 1, 'client_request_id': 'lottery-pause-race'}
        missed, release = Event(), Event()
        find_original = services._existing_lottery_batch

        def read_after_commit(*args, **kwargs):
            result = find_original(*args, **kwargs)
            if result is None and current_thread().name.startswith('lottery-pausing'):
                missed.set()
                if not release.wait(10):
                    raise TimeoutError('等待原抽奖提交超时')
            return result

        def retry():
            close_old_connections()
            try:
                pending = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=client.defaults['HTTP_AUTHORIZATION'])
                return pending.post(self.url, body, format='json')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='lottery-pausing') as workers, \
                patch.object(services, '_existing_lottery_batch', side_effect=read_after_commit):
            pending = workers.submit(retry)
            try:
                self.assertTrue(missed.wait(10), '先开始的请求没有读取到空的原号')
                succeeded = client.post(self.url, body, format='json')
                self.assertEqual(succeeded.status_code, 200, succeeded.data)
                with store_context(self.left):
                    self.assertTrue(pause_wallet_writes('lottery-race-pause'))
            finally:
                release.set()
            response = pending.result(timeout=10)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, succeeded.data)
        with store_context(self.left):
            self.assertEqual(LotteryBatch.objects.filter(account=owner).count(), 1)
            self.assertEqual(Transaction.objects.filter(wallet__account=owner, tx_type='GIFT').count(), 1)

    def test_ten_draw_recovery_reconciles_the_original_points_awards_and_balance(self):
        owner, client = self.seed(self.left, 'sl.esports.club', points=100_000)
        body = {'campaign_id': 77001, 'count': 10, 'version': 1, 'client_request_id': 'lottery-cutover-ten'}
        with store_context(self.left):
            prize = LotteryPrize.objects.get(campaign_id=77001)
            LotteryPrize.objects.filter(pk=prize.pk).update(probability=1)
            points = RewardItem.objects.create(code='wallet-cutover-points', name='隔离积分奖', kind='POINTS',
                                               point_value=1, is_active=True, in_shop=False)
            LotteryPrize.objects.create(campaign_id=77001, reward=points, probability=9999, sort_order=1)
            with patch('engagement.services.secrets.randbelow', side_effect=lambda upper: upper - 1):
                awarded = client.post(self.url, body, format='json')
            self.assertEqual(awarded.status_code, 200, awarded.data)
            batch = LotteryBatch.objects.get(account=owner)
            self.assertEqual((batch.total_point_cost, batch.points_balance), (1000, 900))
            self.assertEqual(PointLedger.objects.filter(account=owner, kind='LOTTERY_AWARD').count(), 9)
            self.assertTrue(pause_wallet_writes('lottery-ten-replay'))
            self.assertEqual(client.post(self.url, body, format='json').data, awarded.data)
            LotteryBatch.objects.filter(pk=batch.pk).update(points_balance=901)
            invalid = client.post(self.url, body, format='json')
            self.assertEqual((invalid.status_code, invalid.data.get('errorCode')), (409, 'LOTTERY_RECEIPT_REVIEW'))
            self.assertEqual(Transaction.objects.filter(wallet__account=owner, tx_type='GIFT').count(), 1)
