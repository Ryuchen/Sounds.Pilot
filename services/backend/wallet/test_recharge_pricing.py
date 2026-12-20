"""Real store recharge quotes and guarded accounting with synthetic accounts."""
from django.test import override_settings
from unittest.mock import patch
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import RechargePackage
from orders.tests.factories import make_console_user, make_user
from wallet.models import RechargeGiftApproval, RechargeRecord, Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_RECHARGE_PROOF=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class RechargePricingTest(APITestCase):
    def setUp(self):
        staff = make_console_user(['wallet:view', 'wallet:recharge', 'wallet:adjust', 'engagement:view', 'engagement:edit'])
        self.staff = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = self.staff
        staff.admin_membership.save(update_fields=['account'])
        self.boss = get_or_create_account_for_legacy_user(make_user())
        self.client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.staff)[0])
        manager = make_console_user(['recharge:view', 'recharge:gift_approve'])
        manager_account = get_or_create_account_for_legacy_user(manager)
        manager.admin_membership.account = manager_account
        manager.admin_membership.save(update_fields=['account'])
        self.manager = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(manager_account)[0])
        RechargePackage.objects.create(amount=300000, gift_amount=10000, active=True)
        self.high = RechargePackage.objects.create(amount=600000, gift_amount=25000, active=True)
        RechargePackage.objects.create(amount=100000, gift_amount=99999, active=False)

    def quote(self, amount, **params):
        response = self.client.get('/api/admin/wallets/recharge-quote/', {'amount': amount, **params})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_recharge_package_edits_follow_current_wallet_unit_and_quote(self):
        from wallet.models import WALLET_COIN_UNITS_KEY, SystemConfig

        url = '/api/admin/recharge-packages/'
        detail = f'{url}{self.high.pk}/'
        original = self.client.get(detail).data['data']
        self.assertEqual((original['amount'], original['gift_amount']), (600000, 25000))
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        listing = self.client.get(url).data['data']
        self.assertEqual(listing.get('coin_units_per_coin'), 100)
        current = next(entry for entry in listing['list'] if entry['id'] == self.high.pk)
        self.assertEqual((current['amount'], current['gift_amount'], current['coin_units_per_coin']), (6000000, 250000, 100))
        self.assertEqual(self.client.get(detail).data['data'], current)
        active = self.client.get('/api/admin/wallets/recharge-packages/').data['data']
        self.assertIn({'id': self.high.pk, 'amount': 6000000, 'gift_amount': 250000,
            'coin_units_per_coin': 100, 'points_rule': 'VIP_AT_PAYMENT'}, active)
        quote = self.quote(6000000, coin_units_per_coin=100)
        stale = self.client.patch(detail, {'gift_amount': 26000}, format='json')
        self.assertEqual((stale.status_code, stale.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'))
        for amounts in ({'amount': 6010001}, {'gift_amount': 260001}, {'amount': 3000000}):
            with self.subTest(amounts=amounts):
                self.assertEqual(self.client.patch(detail, {**amounts, 'coin_units_per_coin': 100}, format='json').status_code, 400)
        saved = self.client.patch(detail, {'gift_amount': 260000, 'coin_units_per_coin': 100}, format='json')
        self.assertEqual((saved.status_code, saved.data['data']['gift_amount']), (200, 260000))
        self.high.refresh_from_db()
        self.assertEqual((self.high.amount, self.high.gift_amount), (600000, 26000))
        fresh = self.quote(6000000, coin_units_per_coin=100)
        self.assertNotEqual(fresh['version'], quote['version'])
        self.assertEqual((quote['gift_amount'], fresh['gift_amount']), (250000, 260000))
        rejected = self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.boss.pk, 'amount': 6000000, 'gift_amount': quote['gift_amount'],
            'coin_units_per_coin': 100, 'bonus_version': quote['version'],
            'trade_no': 'old-config-proof', 'client_request_id': 'old-config-proof',
        }, format='json')
        self.assertEqual((rejected.status_code, rejected.data['errorCode']), (409, 'RECHARGE_BONUS_CHANGED'))
        self.assertFalse(Transaction.objects.exists())

    def test_recharge_package_edit_rechecks_permissions_after_acquiring_the_configuration_lock(self):
        from console.models import AdminMembership
        from engagement.recharge_pricing import lock_recharge_packages

        def revoke_then_lock():
            AdminMembership.objects.filter(account=self.staff).update(is_active=False)
            return lock_recharge_packages()

        with (override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
              patch('wallet.book_write_gate.admit_wallet_write'),
              patch('engagement.recharge_pricing.lock_recharge_packages', side_effect=revoke_then_lock)):
            response = self.client.patch(f'/api/admin/recharge-packages/{self.high.pk}/',
                                         {'gift_amount': 26000}, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        self.high.refresh_from_db()
        self.assertEqual(self.high.gift_amount, 25000)

    def test_hundredths_recharge_preserves_cash_and_original_receipt(self):
        from tempfile import TemporaryDirectory
        from engagement.models import PointFundingLot
        from engagement.services import wallet_funding_parts
        from engagement.views import member_data
        from orders.tests.test_release_flow import screenshot

        RechargePackage.objects.create(amount=105, gift_amount=8, active=True)
        endpoint = '/api/admin/wallets/recharge/'
        media = self.enterContext(TemporaryDirectory(prefix='pilot-recharge-hundredths-'))

        def post(payload):
            with override_settings(REQUIRE_RECHARGE_PROOF=True, MEDIA_ROOT=media):
                return self.client.post(endpoint, {**payload, 'proof_image': screenshot()}, format='multipart')

        old = {'account_id': self.boss.pk, 'amount': 105, 'gift_amount': 8,
               'trade_no': 'old-unit-receipt', 'client_request_id': 'old-unit-receipt'}
        first = post(old)
        self.assertEqual(first.data['code'], 0, first.data)
        old_record = RechargeRecord.objects.get(trade_no=old['trade_no'])
        old_snapshot = old_record.bonus_snapshot
        wallet = Wallet.objects.get(account=self.boss)
        # Simulate the wallet's exact balance cutover while preserving each original posting.
        Wallet.objects.filter(pk=wallet.pk).update(coin_units_per_coin=100, balance=1130,
                                                   total_recharge=1050, total_gift=80)
        quote = self.quote(1050, coin_units_per_coin=100)
        self.assertEqual((quote['gift_amount'], quote['remaining'], quote['coin_units_per_coin']), (80, 0, 100))
        self.assertNotEqual(quote['version'], old_snapshot['version'])
        payload = {**old, 'amount': 1050, 'gift_amount': 80, 'coin_units_per_coin': 100,
                   'trade_no': 'new-unit-receipt', 'client_request_id': 'new-unit-receipt',
                   'bonus_version': quote['version']}
        non_cash = post({**payload, 'amount': 1051})
        self.assertGreaterEqual(non_cash.data['code'], 400, non_cash.data)
        stale = post({key: value for key, value in payload.items() if key != 'coin_units_per_coin'})
        self.assertEqual(stale.status_code, 409, stale.data)
        result = post(payload)
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual(result.data['data']['credited_coins'], 11)
        self.assertEqual(result.data['data']['wallet']['coin_units_per_coin'], 100)
        self.assertEqual(result.data['data']['record']['paid_fen'], 105)
        self.assertEqual(result.data['data']['record']['coin_units_per_coin'], 100)
        new_record = RechargeRecord.objects.get(trade_no=payload['trade_no'])
        self.assertEqual(new_record.bonus_snapshot, quote)
        self.assertEqual((new_record.recharge_tx.coin_units_per_coin, new_record.gift_tx.coin_units_per_coin), (100, 100))
        self.assertEqual(list(PointFundingLot.objects.filter(account=self.boss).order_by('pk').values_list(
            'remaining', 'gift_remaining', 'coin_units_per_coin')), [(113, 8, 10), (1130, 80, 100)])
        wallet.refresh_from_db()
        self.assertEqual((wallet.balance, wallet.total_recharge, wallet.total_gift), (2260, 2100, 160))
        self.assertEqual(wallet_funding_parts(wallet), {'prepaid_balance': 2100, 'gift_balance': 160, 'compensation_balance': 0})
        member = member_data(self.boss)
        self.assertEqual((member['recharge_amount'], member['recharge_coin_units_per_coin']), (2100, 100))
        buyer = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.boss)[0])
        projection = buyer.get('/api/wallet/transactions/').data['data']
        self.assertEqual((projection['balance'], projection['coin_units_per_coin']), (2260, 100))
        self.assertCountEqual([(row['amount'], row['coin_units_per_coin']) for row in projection['transactions']],
                              [(105, 10), (8, 10), (1050, 100), (80, 100)])
        for original in (old, payload):
            replay = post(original)
            self.assertTrue(replay.data['data']['replayed'], replay.data)
            self.assertEqual(replay.data['data']['credited_coins'], 11)
        conflict = post({**payload, 'trade_no': old['trade_no'], 'client_request_id': 'changed-unit-receipt'})
        self.assertEqual(conflict.status_code, 409, conflict.data)
        changed_unit = post({**old, 'coin_units_per_coin': 100})
        self.assertEqual(changed_unit.status_code, 409, changed_unit.data)
        old_record.refresh_from_db()
        self.assertEqual((old_record.recharge_tx.amount, old_record.recharge_tx.coin_units_per_coin), (105, 10))
        self.assertEqual(old_record.bonus_snapshot, old_snapshot)
        self.assertEqual(Transaction.objects.filter(wallet=wallet).count(), 4)

        detail = f'/api/admin/recharge-records/{new_record.pk}/'
        admin_read = self.manager.get(detail)
        self.assertEqual(admin_read.data['data']['paid_fen'], 105)
        Transaction.objects.filter(pk=new_record.recharge_tx_id).update(coin_units_per_coin=10)
        self.assertIsNone(self.manager.get(detail).data['data']['paid_fen'])
        self.assertIsNone(member_data(self.boss)['recharge_amount'])
        self.assertEqual(post(payload).status_code, 409)
        Transaction.objects.filter(pk=new_record.recharge_tx_id).update(coin_units_per_coin=100)
        Transaction.objects.filter(pk=new_record.recharge_tx_id).update(balance_after=0)
        self.assertIsNone(self.manager.get(detail).data['data']['paid_fen'])
        self.assertIsNone(member_data(self.boss)['recharge_amount'])
        self.assertEqual(post(payload).status_code, 409)

    def test_preexisting_gift_approval_posts_in_current_wallet_units(self):
        from engagement.models import PointFundingLot
        from engagement.services import wallet_funding_parts

        payload = {'account_id': self.boss.pk, 'amount': 105, 'gift_amount': 8,
                   'trade_no': 'pending-legacy-gift', 'client_request_id': 'pending-legacy-gift'}
        path = '/api/admin/wallets/recharge/'
        first = self.client.post(path, payload, format='json')
        self.assertTrue(first.data['data']['gift_approval_pending'], first.data)
        record = RechargeRecord.objects.get()
        wallet = record.recharge_tx.wallet
        Wallet.objects.filter(pk=wallet.pk).update(coin_units_per_coin=100, balance=1050, total_recharge=1050)
        endpoint = f'/api/admin/recharge-records/{record.pk}/gift-decision/'
        decision = {'decision': 'APPROVED', 'reason': '核对原档位'}
        for _ in range(2):
            result = self.manager.post(endpoint, decision, format='json')
            self.assertEqual(result.status_code, 200, result.data)
        record.refresh_from_db()
        wallet.refresh_from_db()
        tx = record.gift_tx
        self.assertEqual((record.gift_amount, record.gift_approval.requested_amount, tx.amount, tx.coin_units_per_coin),
                         (8, 8, 80, 100))
        self.assertEqual((wallet.balance, wallet.total_recharge, wallet.total_gift), (1130, 1050, 80))
        gift_lot = PointFundingLot.objects.get(source_key=f'wallet-adjust:{tx.pk}')
        self.assertEqual((gift_lot.remaining, gift_lot.coin_units_per_coin), (80, 100))
        self.assertEqual(wallet_funding_parts(wallet), {'prepaid_balance': 1050, 'gift_balance': 80, 'compensation_balance': 0})
        self.assertTrue(self.client.post(path, payload, format='json').data['data']['replayed'])

    def test_legacy_approved_gift_remains_provable_after_lot_precision_change(self):
        from engagement.models import PointFundingLot

        path = '/api/admin/wallets/recharge/'
        payment = {'account_id': self.boss.pk, 'amount': 105, 'gift_amount': 8,
                   'trade_no': 'approved-legacy-gift', 'client_request_id': 'approved-legacy-gift'}
        posted = self.client.post(path, payment, format='json')
        self.assertTrue(posted.data['data']['gift_approval_pending'], posted.data)
        record = RechargeRecord.objects.get()
        approval_path = f'/api/admin/recharge-records/{record.pk}/gift-decision/'
        decision = {'decision': 'APPROVED', 'reason': '核对原赠送'}
        self.assertEqual(self.manager.post(approval_path, decision, format='json').status_code, 200)
        wallet = record.recharge_tx.wallet
        Wallet.objects.filter(pk=wallet.pk).update(coin_units_per_coin=100, balance=1130, total_recharge=1050, total_gift=80)
        adjusted = self.client.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {
            'amount': -1051, 'coin_units_per_coin': 100, 'remark': '核对已记账余额', 'client_request_id': 'adjust-legacy-gift',
        }, format='json')
        self.assertEqual(adjusted.data['code'], 0, adjusted.data)
        self.assertEqual(adjusted.data['data']['balance'], 79)
        record.refresh_from_db()
        lot = PointFundingLot.objects.get(source_key=f'wallet-adjust:{record.gift_tx_id}')
        self.assertEqual((lot.remaining, lot.coin_units_per_coin), (79, 100))
        self.assertEqual((record.gift_tx.amount, record.gift_tx.coin_units_per_coin), (8, 10))
        self.assertEqual(self.manager.post(approval_path, decision, format='json').status_code, 200)
        replay = self.client.post(path, payment, format='json')
        self.assertTrue(replay.data['data']['replayed'], replay.data)
        self.assertIsNotNone(record.user_id)
        Wallet.objects.filter(pk=wallet.pk).update(user_id=None)
        disputed = self.manager.post(approval_path, decision, format='json')
        self.assertEqual(disputed.status_code, 409, disputed.data)
        self.assertIsNone(Wallet.objects.get(pk=wallet.pk).user_id)

    @override_settings(RECHARGE_RECEIPT_NOTICE_RECOVERY_ENABLED=True, RECHARGE_GIFT_DECISION_NOTICE_RECOVERY_ENABLED=True)
    def test_hundredths_gift_approval_records_sub_tenth_and_cash_evidence(self):
        from console.payroll_calculation import eligible_recharges
        from site_messages.models import RechargeGiftDecisionNotice, RechargeReceiptNotice
        from engagement.services import wallet_funding_parts
        from wallet.services import get_wallet

        wallet = get_wallet(account_id=self.boss.pk)
        Wallet.objects.filter(pk=wallet.pk).update(coin_units_per_coin=100)
        payload = {'account_id': self.boss.pk, 'amount': 1050, 'gift_amount': 87, 'coin_units_per_coin': 100,
                   'trade_no': 'pending-hundredths-gift', 'client_request_id': 'pending-hundredths-gift'}
        with self.captureOnCommitCallbacks(execute=True):
            posted = self.client.post('/api/admin/wallets/recharge/', payload, format='json')
        self.assertTrue(posted.data['data']['gift_approval_pending'], posted.data)
        record = eligible_recharges().get(trade_no=payload['trade_no'])
        self.assertEqual(record.paid_fen, 105)
        self.assertIsNone(posted.data['data']['record']['paid_fen'])
        notice = RechargeReceiptNotice.objects.select_related('message').get(recharge=record)
        self.assertEqual(notice.status, 'SENT')
        self.assertIn('到账 10 ', notice.message.preview)
        with self.captureOnCommitCallbacks(execute=True):
            result = self.manager.post(f'/api/admin/recharge-records/{record.pk}/gift-decision/',
                                       {'decision': 'APPROVED'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        record.refresh_from_db()
        wallet.refresh_from_db()
        gift_notice = RechargeGiftDecisionNotice.objects.select_related('message').get(approval=record.gift_approval)
        self.assertEqual((gift_notice.status, gift_notice.amount), ('SENT', 87))
        self.assertIn('赠送 0 ', gift_notice.message.preview)
        self.assertEqual((record.gift_tx.amount, record.gift_tx.coin_units_per_coin, wallet.balance), (87, 100, 1137))
        self.assertEqual(wallet_funding_parts(wallet), {'prepaid_balance': 1050, 'gift_balance': 87, 'compensation_balance': 0})

    def test_greedy_combinations_are_store_rules_not_best_promotion(self):
        for amount, bonus, remaining, counts in [(700000, 25000, 100000, [1]),
                (900000, 35000, 0, [1, 1]), (1200000, 50000, 0, [2]), (200000, 0, 200000, [])]:
            result = self.quote(amount)
            self.assertEqual((result['gift_amount'], result['remaining']), (bonus, remaining))
            self.assertEqual([row['count'] for row in result['matches']], counts)

    def test_recharge_notice_floors_total_after_adding_principal_and_gift(self):
        from site_messages.models import Message

        RechargePackage.objects.create(amount=105, gift_amount=8, active=True)
        for recovery_enabled in (False, True):
            with self.subTest(recovery_enabled=recovery_enabled), override_settings(
                RECHARGE_RECEIPT_NOTICE_RECOVERY_ENABLED=recovery_enabled,
            ):
                key = f'isolated-recharge-display-{recovery_enabled}'
                notices = Message.objects.filter(recipient_account=self.boss, title='充值已到账')
                count_before = notices.count()
                with self.captureOnCommitCallbacks(execute=True):
                    result = self.client.post('/api/admin/wallets/recharge/', {
                        'account_id': self.boss.pk, 'amount': 105, 'gift_amount': 8,
                        'trade_no': key, 'client_request_id': key,
                    }, format='json')
                self.assertEqual(result.status_code, 200, result.data)
                self.assertEqual(result.data['data']['credited_coins'], 11)
                self.assertEqual(notices.count(), count_before + 1)
                self.assertIn('到账 11 ', notices.latest('id').preview)
                record = RechargeRecord.objects.get(trade_no=key)
                self.assertEqual((record.amount, record.gift_amount, record.total_amount), (105, 8, 113))

    def test_real_recharge_preserves_snapshot_and_rejects_stale_bonus(self):
        quote = self.quote(900000)
        payload = {'account_id': self.boss.pk, 'amount': 900000, 'gift_amount': 35000,
                   'trade_no': 'synthetic-guarded-1', 'client_request_id': 'synthetic-guarded-1', 'bonus_version': quote['version']}
        update = self.client.patch(f'/api/admin/recharge-packages/{self.high.pk}/', {'gift_amount': 26000}, format='json')
        self.assertEqual(update.status_code, 200, update.data)
        stale = self.client.post('/api/admin/wallets/recharge/', {**payload, 'gift_amount': 35000}, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertEqual(stale.data['errorCode'], 'RECHARGE_BONUS_CHANGED')
        quote = self.quote(900000)
        result = self.client.post('/api/admin/wallets/recharge/', {**payload, 'gift_amount': 36000,
                                  'bonus_version': quote['version']}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        record = RechargeRecord.objects.get()
        wallet = Wallet.objects.get(account=self.boss)
        self.assertEqual((record.amount, record.gift_amount, wallet.balance), (900000, 36000, 936000))
        self.assertEqual(record.bonus_snapshot, quote)
        self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='TOPUP').count(), 1)
        self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='GIFT').count(), 1)
        repeat = self.client.post('/api/admin/wallets/recharge/', {**payload, 'gift_amount': 36000,
                                  'bonus_version': quote['version']}, format='json')
        # 现行幂等：同键同内容按原回执恢复（code 0＋replayed），不重复入账。
        self.assertEqual(repeat.data['code'], 0, repeat.data)
        self.assertTrue(repeat.data['data']['replayed'])
        self.assertEqual(RechargeRecord.objects.count(), 1)

    def test_custom_bonus_credits_principal_then_approval_credits_once(self):
        quote = self.quote(900000)
        result = self.client.post('/api/admin/wallets/recharge/', {'account_id': self.boss.pk, 'amount': 900000,
            'gift_amount': 40000, 'trade_no': 'synthetic-approval', 'client_request_id': 'synthetic-approval',
            'bonus_version': quote['version']}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data['data']['gift_approval_pending'])
        record = RechargeRecord.objects.get()
        approval = RechargeGiftApproval.objects.get(recharge=record)
        wallet = Wallet.objects.get(account=self.boss)
        self.assertEqual((wallet.balance, record.gift_amount, approval.standard_amount, approval.requested_amount),
                         (900000, 0, 35000, 40000))
        from engagement.services import wallet_funding_parts
        self.assertEqual(wallet_funding_parts(wallet), {'prepaid_balance': 900000, 'gift_balance': 0, 'compensation_balance': 0})
        adjustment = self.client.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {'amount': -1000,
            'balance_kind': 'PREPAID', 'remark': '隔离核对本金', 'client_request_id': 'synthetic-principal-adjust'}, format='json')
        self.assertEqual(adjustment.status_code, 200, adjustment.data)
        endpoint = f'/api/admin/recharge-records/{record.pk}/gift-decision/'
        denied = self.client.post(endpoint, {'decision': 'APPROVED'}, format='json')
        self.assertEqual(denied.status_code, 403)
        decided = self.manager.post(endpoint, {'decision': 'APPROVED', 'reason': '核对同意'}, format='json')
        self.assertEqual(decided.status_code, 200, decided.data)
        wallet.refresh_from_db(); record.refresh_from_db(); approval.refresh_from_db()
        self.assertEqual((wallet.balance, record.gift_amount, approval.status), (939000, 40000, 'APPROVED'))
        self.assertEqual(wallet_funding_parts(wallet), {'prepaid_balance': 899000, 'gift_balance': 40000, 'compensation_balance': 0})
        self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='GIFT').count(), 1)
        replay = self.manager.post(endpoint, {'decision': 'APPROVED', 'reason': '核对同意'}, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(self.manager.post(endpoint, {'decision': 'REJECTED'}, format='json').status_code, 409)
        wallet.refresh_from_db(); self.assertEqual(wallet.balance, 939000)

    @override_settings(REQUIRE_RECHARGE_PROOF=True)
    def test_same_receipt_replays_across_staff_and_request_ids(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from tempfile import TemporaryDirectory
        from orders.tests.test_release_flow import screenshot

        media = TemporaryDirectory(prefix='pilot-recharge-replay-')
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        staff = make_console_user(['wallet:recharge'])
        other = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = other
        staff.admin_membership.save(update_fields=['account'])
        other_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(other)[0])
        path = '/api/admin/wallets/recharge/'
        payload = {'account_id': self.boss.pk, 'amount': 300000, 'gift_amount': 10000,
                   'trade_no': 'Receipt-ABC', 'client_request_id': 'original-recharge'}

        def post(client, **changes):
            return client.post(path, {**payload, 'proof_image': screenshot(), **changes}, format='multipart')

        first = post(self.client)
        self.assertEqual((first.status_code, first.data['code']), (200, 0), first.data)
        replay = post(other_client, trade_no=' receipt-abc ', client_request_id='other-staff-retry')
        self.assertEqual((replay.status_code, replay.data['code']), (200, 0), replay.data)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['record'], first.data['data']['record'])
        self.high.gift_amount += 1
        self.high.save(update_fields=['gift_amount'])
        new_version = self.quote(300000)['version']
        same_staff = post(self.client, client_request_id='same-staff-new-id', bonus_version=new_version,
                          remark='另一位同事已核对')
        self.assertTrue(same_staff.data['data']['replayed'], same_staff.data)
        self.assertEqual(same_staff.data['data']['record'], first.data['data']['record'])
        changed_note = post(self.client, client_request_id='same-staff-new-id', bonus_version=new_version,
                            remark='改用同一个请求号补说明')
        self.assertEqual(changed_note.status_code, 409, changed_note.data)

        other_boss = get_or_create_account_for_legacy_user(make_user())
        for changes in ({'amount': 300001}, {'account_id': other_boss.pk}, {'gift_amount': 0},
                        {'proof_image': SimpleUploadedFile('changed.png', b'different', content_type='image/png')}):
            conflict = post(other_client, client_request_id='conflicting-retry', **changes)
            self.assertEqual(conflict.status_code, 409, conflict.data)
        reused_key = post(other_client, trade_no='Different-Receipt', client_request_id='other-staff-retry')
        self.assertEqual(reused_key.status_code, 409, reused_key.data)
        repeated = post(other_client, client_request_id='other-staff-retry')
        self.assertEqual(repeated.status_code, 200, repeated.data)

        record = RechargeRecord.objects.get()
        self.assertEqual(record.operator_account_id, self.staff.pk)
        wallet = Wallet.objects.get(account=self.boss)
        self.assertEqual((wallet.balance, wallet.total_recharge, wallet.total_gift), (310000, 300000, 10000))
        self.assertEqual(list(Transaction.objects.filter(wallet=wallet).order_by('pk').values_list('tx_type', 'amount')),
                         [('TOPUP', 300000), ('GIFT', 10000)])
        self.assertFalse(Wallet.objects.filter(account=other_boss).exists())
        RechargeRecord.objects.filter(pk=record.pk).update(trade_no='damaged-trade-number')
        for key in ('other-staff-retry', 'new-key-after-tamper'):
            conflict = post(other_client, client_request_id=key)
            self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(post(self.client).status_code, 409)

    def test_historical_receipt_requires_original_request_for_replay(self):
        from tempfile import TemporaryDirectory
        from orders.tests.test_release_flow import screenshot

        path = '/api/admin/wallets/recharge/'
        media = self.enterContext(TemporaryDirectory(prefix='pilot-historical-recharge-receipt-'))
        self.enterContext(override_settings(MEDIA_ROOT=media))
        payload = {'account_id': self.boss.pk, 'amount': 300000, 'trade_no': 'older-receipt',
                   'client_request_id': 'original-historical-id'}

        def post(body):
            return self.client.post(path, {**body, 'proof_image': screenshot()}, format='multipart')

        first = post(payload)
        self.assertEqual(first.data['code'], 0, first.data)
        RechargeRecord.objects.filter(pk=first.data['data']['record']['id']).update(receipt_fingerprint=None)
        repeat = post(payload)
        self.assertTrue(repeat.data['data']['replayed'], repeat.data)
        conflict = post({**payload, 'client_request_id': 'new-historical-id'})
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(Wallet.objects.get(account=self.boss).balance, 310000)
        self.assertEqual(Transaction.objects.filter(wallet__account=self.boss, tx_type='TOPUP').count(), 1)

    def test_rejected_custom_bonus_credits_the_frozen_standard_amount(self):
        quote = self.quote(900000)
        result = self.client.post('/api/admin/wallets/recharge/', {'account_id': self.boss.pk, 'amount': 900000,
            'gift_amount': 1000, 'trade_no': 'synthetic-reject', 'client_request_id': 'synthetic-reject',
            'bonus_version': quote['version']}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        record = RechargeRecord.objects.get()
        self.high.gift_amount = 1; self.high.save(update_fields=['gift_amount'])
        decided = self.manager.post(f'/api/admin/recharge-records/{record.pk}/gift-decision/',
                                    {'decision': 'REJECTED', 'reason': '恢复标准赠送'}, format='json')
        self.assertEqual(decided.status_code, 200, decided.data)
        record.refresh_from_db()
        self.assertEqual((record.gift_amount, record.gift_approval.status), (35000, 'REJECTED'))

    def test_approval_ledger_failure_rolls_back_status_and_wallet(self):
        quote = self.quote(900000)
        result = self.client.post('/api/admin/wallets/recharge/', {'account_id': self.boss.pk, 'amount': 900000,
            'gift_amount': 40000, 'trade_no': 'synthetic-rollback', 'client_request_id': 'synthetic-rollback',
            'bonus_version': quote['version']}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        record = RechargeRecord.objects.get()
        with patch('engagement.services.record_wallet_adjustment', side_effect=ValueError('synthetic ledger failure')):
            with self.assertRaises(ValueError):
                self.manager.post(f'/api/admin/recharge-records/{record.pk}/gift-decision/',
                                  {'decision': 'APPROVED'}, format='json')
        record.refresh_from_db()
        self.assertEqual((record.gift_amount, record.gift_approval.status), (0, 'PENDING'))
        wallet = Wallet.objects.get(account=self.boss)
        self.assertEqual(wallet.balance, 900000)
        self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='GIFT').count(), 0)

    def test_invalid_active_tier_cannot_be_quoted_or_recharged(self):
        RechargePackage.objects.create(amount=0, gift_amount=100, active=True)
        self.assertEqual(self.client.get('/api/admin/wallets/recharge-quote/', {'amount': 100}).status_code, 400)
        result = self.client.post('/api/admin/wallets/recharge/', {'account_id': self.boss.pk, 'amount': 100,
            'trade_no': 'invalid-tier', 'client_request_id': 'invalid-tier'}, format='json')
        self.assertEqual(result.status_code, 409, result.data)
        self.assertFalse(RechargeRecord.objects.exists())
