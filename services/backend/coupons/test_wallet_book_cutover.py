from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_statements, require_disposable_mysql
from coupons.models import Coupon, UserCoupon, VipMonthlyCouponGrant
from engagement.models import MemberProfile, VipTier
from orders.discount_recommendation import service_discount_options
from orders.discount_selection import preview_selected_discount, signed_option
from orders.tests.factories import make_boss_type, make_console_user, make_promotion, make_service
from stores.context import store_context
from stores.db import transaction
from stores.models import StoreDomain
from wallet.book_write_gate import lock_wallet_book_gate
from wallet.models import Transaction, Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
                   LEGACY_FORCE_AUTH_COMPAT=False)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class CouponWalletCutoverTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    path = '/api/coupons/mine/'

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.hosts = {self.left.slug: 'sl.esports.club', self.right.slug: 'xa.esports.club'}
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=list(self.hosts.values())))

    def owner(self, store):
        host = self.hosts[store.slug]
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        with store_context(store):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            tier = VipTier.objects.create(level=2, boss_type=make_boss_type(), recharge_threshold=100,
                                         monthly_coupon_count=2, monthly_discount=80, benefits={'issuance': {}})
            owner = ClubAccount.objects.create_account(pk=63041, username='coupon-cutover-owner', account_type='BOSS',
                                                       boss_type=tier.boss_type)
            coupon = Coupon.objects.create(name='原有折扣券', discount_type='RATE', discount_rate=91, amount=0,
                                           threshold=57, is_public=False)
            original = UserCoupon.objects.create(account=owner, coupon=coupon, business_cycle=owner.business_cycle)
            token, _ = issue_account_tokens(owner)
            return owner, original, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def mine(self, client, **query):
        response = client.get(self.path, query)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True)
    def test_independent_discount_options_follow_the_store_unit_and_preserve_original_signatures(self):
        from django.core import signing

        from engagement.services import config
        from orders.discount_selection import SALT

        def prepare(store):
            owner, owned, client = self.owner(store)
            with store_context(store):
                config()
                service = make_service(price=10000)
                make_promotion(title='隔离优惠活动', discount_rate=85)
                owned.coupon.discount_type = 'DIRECT'
                owned.coupon.amount = 3000
                owned.coupon.threshold = 0
                owned.coupon.save(update_fields=['discount_type', 'amount', 'threshold'])
            return owner, owned, service, client

        def preview(client, service):
            response = client.post('/api/orders/discount-options-preview/', {'service_id': service.pk}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            return response.data['data']

        owner, owned, service, client = prepare(self.left)
        _, _, right_service, right_client = prepare(self.right)
        with store_context(self.left):
            old = preview(client, service)['options'][0]
            self.assertEqual((old['amount'], old['coupon_id']), (5500, owned.pk))
            self.assertTrue(pause_wallet_writes('discount-preview-cutover'))
            self.assertTrue(convert_live_wallets(pause_request_id='discount-preview-cutover')['changed'])
            current = preview(client, service)
            self.assertEqual(current.get('coin_units_per_coin'), 100)
            option = current['options'][0]
            self.assertEqual([option[key] for key in ('original_amount', 'promo_discount', 'coupon_discount', 'amount')],
                             [100000, 15000, 30000, 55000])
            self.assertEqual(signing.loads(option['selection_token'], salt=SALT), signing.loads(old['selection_token'], salt=SALT))
            selected, _, coupon = preview_selected_discount(owner, service, 1, old['selection_token'])
            self.assertEqual((selected.amount, coupon.pk), (5500, owned.pk))
            self.assertFalse(Wallet.objects.filter(account=owner).exists())
            self.assertFalse(Transaction.objects.exists())
            owned.refresh_from_db()
            self.assertEqual(owned.status, 'UNUSED')
        other = preview(right_client, right_service)
        self.assertEqual((other.get('coin_units_per_coin', 10), other['options'][0]['amount']), (10, 5500))

    def staff_for(self, store):
        user = make_console_user(['coupon:view', 'coupon:edit'])
        operator = get_or_create_account_for_legacy_user(user)
        membership = user.admin_membership
        membership.account = operator
        membership.save(update_fields=['account'])
        token, _ = issue_account_tokens(operator)
        return membership, APIClient(HTTP_HOST=self.hosts[store.slug], HTTP_AUTHORIZATION=f'Bearer {token}')

    def test_coupon_list_reads_existing_rights_while_paused_and_issues_once_after_cutover(self):
        owner, original, client = self.owner(self.left)
        other, right_original, right_client = self.owner(self.right)
        with store_context(self.left):
            self.assertTrue(pause_wallet_writes('coupon-list-pause'))
            self.assertEqual([row['id'] for row in self.mine(client)], [original.pk])
            self.assertEqual([row['id'] for row in self.mine(client, usable=1)], [original.pk])
            self.assertFalse(Wallet.objects.filter(account=owner).exists())
            self.assertFalse(MemberProfile.objects.filter(account=owner).exists())
            self.assertFalse(VipMonthlyCouponGrant.objects.filter(account=owner).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='coupon-list-pause')['changed'])
            self.assertEqual([row['id'] for row in self.mine(client)], [original.pk])

        with store_context(self.right):
            right = {row['id']: row for row in self.mine(right_client)}
            self.assertEqual(right[right_original.pk]['discount_rate'], 91)
            self.assertEqual(len(right), 3)
            self.assertEqual(Wallet.objects.get(account=other).coin_units_per_coin, 10)

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('coupon-list-pause', expected_coin_units=100))
            new = {row['id']: row for row in self.mine(client)}
            self.assertEqual(new[original.pk]['discount_rate'], 91)
            self.assertEqual(len(new), 3)
            self.assertEqual({row['discount_rate'] for pk, row in new.items() if pk != original.pk}, {80})
            self.assertEqual({row['id'] for row in self.mine(client)}, set(new))
            self.assertEqual(VipMonthlyCouponGrant.objects.get(account=owner).issued_count, 2)
            self.assertEqual(Wallet.objects.get(account=owner).coin_units_per_coin, 100)

    def test_public_owned_and_admin_coupon_amounts_follow_the_store_contract(self):
        owner, owned, client = self.owner(self.left)
        _, right_owned, right_client = self.owner(self.right)
        with store_context(self.left):
            owned.coupon.is_public = True
            owned.coupon.max_discount = 19
            owned.coupon.save(update_fields=['is_public', 'max_discount'])
            _, staff = self.staff_for(self.left)
            path = f'/api/admin/coupons/{owned.coupon_id}/'
            self.assertEqual(staff.get(path).data['data']['threshold'], 57)
            self.assertNotIn(owned.pk, {row['id'] for row in self.mine(client, usable=1, amount=56)})
            self.assertIn(owned.pk, {row['id'] for row in self.mine(client, usable=1, amount=57)})
            service = make_service(price=10000)
            option = next(row for row in service_discount_options(owner, service, 1) if row.coupon_id == owned.pk)
            signed = signed_option(owner, service, 1, option)
            self.assertTrue(pause_wallet_writes('coupon-contract'))
            self.assertTrue(convert_live_wallets(pause_request_id='coupon-contract')['changed'])
            published = next(row for row in client.get('/api/coupons/').data['data'] if row['id'] == owned.coupon_id)
            mine = next(row for row in self.mine(client) if row['id'] == owned.pk)
            for row in (published, mine, staff.get(path).data['data']):
                self.assertEqual((row['coin_units_per_coin'], row['threshold'], row['max_discount'], row['amount']),
                                 (100, 570, 190, 0))
            empty = staff.get('/api/admin/coupons/', {'is_active': 'false'}).data['data']
            self.assertEqual((empty['list'], empty['coin_units_per_coin']), ([], 100))
            self.assertNotIn(owned.pk, {row['id'] for row in self.mine(client, usable=1, amount=569)})
            self.assertIn(owned.pk, {row['id'] for row in self.mine(client, usable=1, amount=570)})
            verified, _, signed_coupon = preview_selected_discount(owner, service, 1, signed)
            self.assertEqual((verified, signed_coupon.pk), (option, owned.pk))
            blocked = staff.patch(path, {'threshold': 660, 'coin_units_per_coin': 100}, format='json')
            self.assertEqual((blocked.status_code, blocked.data['errorCode']), (503, 'WALLET_BOOK_WRITE_PAUSED'))
            self.assertTrue(resume_wallet_writes('coupon-contract', expected_coin_units=100))

            stale = staff.patch(path, {'threshold': 66}, format='json')
            self.assertEqual((stale.status_code, stale.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'))
            invalid = staff.patch(path, {'threshold': 661, 'coin_units_per_coin': 100}, format='json')
            self.assertEqual(invalid.status_code, 400)
            renamed = staff.patch(path, {'name': '原券更新名称'}, format='json')
            self.assertEqual(renamed.data['data']['threshold'], 570)
            owned.coupon.refresh_from_db()
            self.assertEqual((owned.coupon.threshold, owned.coupon.max_discount), (57, 19))
            updated = staff.patch(path, {'threshold': 660, 'coin_units_per_coin': 100}, format='json')
            self.assertEqual(updated.data['data']['threshold'], 660)
            owned.coupon.refresh_from_db()
            self.assertEqual(owned.coupon.threshold, 66)
            added = staff.post('/api/admin/coupons/', {'name': '切换后发券', 'discount_type': 'THRESHOLD',
                'threshold': 12000, 'amount': 900, 'max_discount': 1500, 'coin_units_per_coin': 100}, format='json')
            self.assertEqual(added.status_code, 201, added.data)
            row = Coupon.objects.get(pk=added.data['data']['id'])
            self.assertEqual((row.threshold, row.amount, row.max_discount), (1200, 90, 150))

        with store_context(self.right):
            unchanged = next(row for row in self.mine(right_client) if row['id'] == right_owned.pk)
            self.assertEqual((unchanged.get('coin_units_per_coin', 10), unchanged['threshold']), (10, 57))

    def test_coupon_amount_change_rechecks_permission_after_waiting_for_the_gate(self):
        _, owned, _ = self.owner(self.left)
        with store_context(self.left):
            membership, staff = self.staff_for(self.left)
            path = f'/api/admin/coupons/{owned.coupon_id}/'

            def request_edit():
                close_old_connections()
                try:
                    return staff.patch(path, {'threshold': 87, 'coin_units_per_coin': 10}, format='json')
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as worker:
                with transaction.atomic():
                    lock_wallet_book_gate(exclusive=True)
                    pending = worker.submit(request_edit)
                    deadline = monotonic() + 10
                    while not mysql_locking_statements(connections[self.left.database_alias],
                            WalletBookWriteGate._meta.db_table, include_shared=True):
                        if pending.done() or monotonic() >= deadline:
                            self.fail('修改优惠券未等待本店钱包门禁')
                        sleep(0.02)
                    membership.roles.clear()
                denied = pending.result(timeout=10)
            self.assertEqual(denied.status_code, 403, denied.data)
            owned.coupon.refresh_from_db()
            self.assertEqual(owned.coupon.threshold, 57)

    def test_public_claims_replay_only_the_original_scope_while_wallet_writes_are_paused(self):
        owner, _, left = self.owner(self.left)
        other, _, right = self.owner(self.right)

        def post(client, coupon):
            return client.post(f'/api/coupons/{coupon.pk}/claim/', {}, format='json')

        def public_coupon():
            return Coupon.objects.create(name='隔离公共券', discount_type='DIRECT', amount=20, total_qty=3)

        with store_context(self.left):
            original = public_coupon()
            pending = public_coupon()
            service = make_service(experience_kind='DAILY_VALUE', platform='PC')
            daily_terms = {'discount_type': 'QUALIFICATION', 'amount': 0, 'experience_kind': 'DAILY_VALUE',
                           'platform': 'PC', 'service_ids': [service.pk]}
            daily = Coupon.objects.create(name='隔离日券', **daily_terms)
            sibling = Coupon.objects.create(name='同平台另一张日券', **daily_terms)
            new_owner = ClubAccount.objects.create_account(username='cutover-coupon-new-owner', account_type='BOSS')
            new_token, _ = issue_account_tokens(new_owner)
            new_client = APIClient(HTTP_HOST=self.hosts[self.left.slug], HTTP_AUTHORIZATION=f'Bearer {new_token}')
            first = post(left, original).data['data']
            now = timezone.now()
            with patch('coupons.claims.timezone', wraps=timezone) as clock:
                clock.now.return_value = now
                first_daily = post(left, daily).data['data']
                original.is_active = False
                original.save(update_fields=['is_active'])
                self.assertTrue(pause_wallet_writes('public-coupon-cutover'))
                replay = post(left, original)
                self.assertEqual((replay.status_code, replay.data['data']),
                    (200, {'id': first['id'], 'status': 'DISABLED', 'replayed': True}))
                self.assertEqual(post(left, daily).data['data']['id'], first_daily['id'])
                for response in (post(left, sibling), post(new_client, pending)):
                    self.assertEqual((response.status_code, response.data.get('errorCode')),
                                     (503, 'WALLET_BOOK_WRITE_PAUSED'), response.data)
                self.assertFalse(Wallet.objects.filter(account=new_owner).exists())
                self.assertFalse(UserCoupon.objects.filter(coupon__in=[sibling, pending]).exists())
                self.assertTrue(convert_live_wallets(pause_request_id='public-coupon-cutover')['changed'])
                clock.now.return_value = now + timedelta(days=1)
                next_day = post(left, daily)
                self.assertEqual((next_day.status_code, next_day.data.get('errorCode')),
                                 (503, 'WALLET_BOOK_WRITE_PAUSED'))
                self.assertTrue(resume_wallet_writes('public-coupon-cutover', expected_coin_units=100))
                again = post(left, daily).data['data']
                self.assertFalse(again['replayed'])
                self.assertNotEqual(again['id'], first_daily['id'])
                self.assertEqual(UserCoupon.objects.filter(account=owner, coupon=daily).count(), 2)
            self.assertFalse(post(new_client, pending).data['data']['replayed'])
            self.assertEqual(Wallet.objects.get(account=new_owner).coin_units_per_coin, 100)
            original.refresh_from_db()
            self.assertEqual(original.claimed_qty, 1)

        with store_context(self.right):
            self.assertEqual(post(right, public_coupon()).data['code'], 0)
            self.assertEqual(Wallet.objects.get(account=other).coin_units_per_coin, 10)

    def test_claim_waiting_for_account_does_not_write_after_login_is_disabled(self):
        owner, _, client = self.owner(self.left)
        with store_context(self.left):
            Wallet.objects.create(account=owner)
            coupon = Coupon.objects.create(name='封禁前领券竞争', amount=10)

            def request_claim():
                close_old_connections()
                try:
                    return client.post(f'/api/coupons/{coupon.pk}/claim/', {}, format='json')
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as worker:
                with transaction.atomic():
                    account = ClubAccount.objects.select_for_update().get(pk=owner.pk)
                    pending = worker.submit(request_claim)
                    deadline = monotonic() + 10
                    while not mysql_locking_statements(connections[self.left.database_alias],
                            ClubAccount._meta.db_table, include_shared=True):
                        if pending.done() or monotonic() >= deadline:
                            self.fail('领券未锁定并重验账号')
                        sleep(0.02)
                    account.is_active = account.can_login = False
                    account.save(update_fields=['is_active', 'can_login'])
                denied = pending.result(timeout=10)
            self.assertEqual(denied.status_code, 400, denied.data)
            coupon.refresh_from_db()
            self.assertEqual(coupon.claimed_qty, 0)
            self.assertFalse(UserCoupon.objects.filter(account=owner, coupon=coupon).exists())
