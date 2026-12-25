from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog, AdminRole
from site_messages.models import Message
from stores.context import store_context
from wallet.models import StoreCardCredit, StoreCardPerk, StoreCardPerkEvent, Transaction, Wallet
from wallet.store_card_issuance import LICENSE_FEATURE
from wallet.store_card_models import save_store_card_draft
from wallet.store_card_perks import PerkRuleError, claim_store_card_perk
from wallet.store_card_perk_models import DEFAULT_CLAIM_WINDOW_DAYS, normalize_promised_perks
from wallet.test_store_card_issuance import OPENING_FEN, StoreCardIssuanceFixtures, store_card_test_settings

PERKS = [
    {'key': 'gift-1', 'kind': 'GIFT', 'title': '开业赠礼兑换', 'quantity': 1},
    {'key': 'comp-2', 'kind': 'COMPANION', 'title': '赠陪体验名额', 'quantity': 3, 'claim_window_days': 90, 'service_id': None},
]


@store_card_test_settings
class StoreCardPerkLifecycleTest(StoreCardIssuanceFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.set_feature_mode('FULL')
        self.configure(store=self.store, threshold=600_000)

    def open_with_perks(self, perks=None):
        perks = PERKS if perks is None else perks
        sale = self.seed_opening(self.store, bank=True, configuration_extra={'promised_perks': perks})
        with self.captureOnCommitCallbacks(execute=True):
            credit = self.credit(sale, 'perk-opening-credit-1')
        return sale, credit.receipt.card

    def client_for(self, account, host='sl.esports.club'):
        with store_context(self.store):
            token = issue_account_tokens(account)[0]
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def staff_with_perk_permission(self):
        with store_context(self.store):
            from stores.tests_foundation import admin
            staff = admin('perk-fulfill-clerk', super_admin=False)
            role = AdminRole.objects.create(code='perk_fulfill_role', name='权益交付', permissions=['engagement:fulfill'])
            staff.admin_membership.roles.add(role)
            return staff

    def test_config_normalization_and_versioned_draft_preserve(self):
        items = normalize_promised_perks(PERKS)
        self.assertEqual(items[0]['claim_window_days'], DEFAULT_CLAIM_WINDOW_DAYS)
        self.assertEqual(items[1]['claim_window_days'], 90)
        for bad in (
            [{'key': 'A', 'kind': 'GIFT', 'title': 'x', 'quantity': 1}],
            [{'key': 'a', 'kind': 'CASH', 'title': 'x', 'quantity': 1}],
            [{'key': 'a', 'kind': 'GIFT', 'title': 'x', 'quantity': True}],
            [{'key': 'a', 'kind': 'GIFT', 'title': 'x', 'quantity': 1, 'claim_window_days': 0}],
            [{'key': 'a', 'kind': 'GIFT', 'title': 'x', 'quantity': 1},
             {'key': 'a', 'kind': 'GIFT', 'title': 'y', 'quantity': 2}],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_promised_perks(bad)

        base = {
            'name': '权益卡档测试', 'opening_fen': OPENING_FEN, 'minimum_renewal_fen': 100,
            'principal_ceiling_fen': 900_000, 'price_rate': 95, 'eligible_service_ids': [11],
        }
        with store_context(self.store):
            from stores.tests_foundation import admin
            clerk = admin('perk-tier-editor', super_admin=False)
            role = clerk.admin_membership.roles.get(code__startswith='foundation_')
            role.permissions = ['dictionary:edit']
            role.save(update_fields=['permissions'])
            draft = save_store_card_draft(clerk, configuration={**base, 'promised_perks': PERKS})
            self.assertEqual(draft.version, 1)
            self.assertEqual(draft.promised_perks[0]['claim_window_days'], 180)
            # Omitting promised_perks preserves configured perks; unchanged terms are idempotent, name change bumps version.
            unchanged = save_store_card_draft(clerk, product=draft, expected_version=1, configuration=base)
            self.assertEqual(unchanged.version, 1)
            self.assertEqual(unchanged.promised_perks[0]['key'], 'gift-1')
            updated_name = save_store_card_draft(clerk, product=draft, expected_version=1, configuration={**base, 'name': '权益卡档改名'})
            self.assertEqual(updated_name.version, 2)
            self.assertEqual(updated_name.promised_perks[0]['quantity'], 1)
            changed = save_store_card_draft(clerk, product=draft, expected_version=2, configuration={
                **base, 'promised_perks': [{**PERKS[0], 'quantity': 2}],
            })
            self.assertEqual(changed.version, 3)
            self.assertEqual(changed.promised_perks[0]['quantity'], 2)
            self.assertEqual(changed.promised_perks[0]['claim_window_days'], 180)

    def test_opening_snapshot_renewal_no_duplicate_and_license_off_keeps_perks(self):
        sale, card = self.open_with_perks()
        with store_context(self.store):
            opening_credit_id = StoreCardCredit.objects.get(receipt__card=card).pk
            perks = list(card.perks.order_by('pk'))
            self.assertEqual(len(perks), 2)
            self.assertEqual(card.opening_perks[1]['claim_window_days'], 90)
            self.assertEqual((perks[0].total_quantity, perks[0].claim_window_days), (1, 180))
            self.assertIsNotNone(perks[0].notified_at)
            self.assertTrue(Message.objects.filter(recipient_account_id=sale.boss.pk, title='店存卡承诺权益已可领取').exists())

            # Replay same credit request: no duplicate perk quota or notice.
            replayed = self.credit(sale, 'perk-opening-credit-1')
            self.assertEqual(replayed.pk, opening_credit_id)
            self.assertEqual(StoreCardCredit.objects.filter(receipt__card=card).count(), 1)
            self.assertEqual(card.perks.count(), 2)
            self.assertEqual(Message.objects.filter(recipient_account_id=sale.boss.pk, title='店存卡承诺权益已可领取').count(), 1)

            # Renewal adds principal but never re-issues card-face promised perks.
            renewal = self.seed_renewal(sale, card, 'PERK-RENEWAL-BANK-01', 20_000)
            self.credit(renewal, 'perk-renewal-credit-1')
            self.assertEqual(card.perks.count(), 2)

            # Turn off PREPAID_CARD license feature: new card issuance closes, existing promised perks stay.
            self.set_feature_mode('OFF')
        owner = self.client_for(sale.boss)
        listed = owner.get(f'/api/wallet/store-cards/{card.pk}/perks/')
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed['Cache-Control'], 'no-store')
        first_id = listed.data['data'][0]['id']
        claim = owner.post(f'/api/wallet/store-cards/{card.pk}/perks/{first_id}/claim/', {
            'quantity': 1, 'expected_version': 1, 'client_request_id': 'perk-claim-license-off',
        }, format='json')
        self.assertEqual(claim.status_code, 200, claim.data)
        self.assertEqual(claim.data['data']['claimed_quantity'], 1)

    def test_claim_redeem_idempotency_permissions_and_immutable_events(self):
        sale, card = self.open_with_perks()
        owner = self.client_for(sale.boss)
        other_boss = self.client_for(ClubAccount.objects.create(
            username='perk-outsider-boss', account_no='perk-outsider-boss', account_type='BOSS'))
        url = f'/api/wallet/store-cards/{card.pk}/perks/'
        listed = owner.get(url).data['data']
        perk = next(row for row in listed if row['key'] == 'comp-2')
        self.assertEqual(perk['total_quantity'], 3)
        self.assertEqual(other_boss.get(url).status_code, 404)
        self.assertEqual(other_boss.post(f'{url}{perk["id"]}/claim/', {
            'quantity': 1, 'expected_version': 1, 'client_request_id': 'perk-claim-outsider',
        }, format='json').status_code, 404)

        body = {'quantity': 2, 'expected_version': 1, 'client_request_id': 'perk-claim-comp-01', 'note': '约本周末时段'}
        first = owner.post(f'{url}{perk["id"]}/claim/', body, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertFalse(first.data['replayed'])
        self.assertEqual((first.data['data']['claimed_quantity'], first.data['data']['version']), (2, 2))
        replay = owner.post(f'{url}{perk["id"]}/claim/', body, format='json')
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.data['replayed'])
        self.assertEqual(replay.data['data']['event_id'], first.data['data']['event_id'])
        conflict = owner.post(f'{url}{perk["id"]}/claim/', {**body, 'quantity': 1}, format='json')
        self.assertEqual(conflict.status_code, 409)
        stale = owner.post(f'{url}{perk["id"]}/claim/', {
            **body, 'client_request_id': 'perk-claim-comp-02', 'quantity': 1,
        }, format='json')
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.data['errorCode'], 'STORE_CARD_PERK_VERSION_CONFLICT')
        excess = owner.post(f'{url}{perk["id"]}/claim/', {
            **body, 'client_request_id': 'perk-claim-comp-03', 'quantity': 2, 'expected_version': 2,
        }, format='json')
        self.assertEqual(excess.status_code, 400)
        self.assertEqual(excess.data['errorCode'], 'STORE_CARD_PERK_QUANTITY_INVALID')
        injected = owner.post(f'{url}{perk["id"]}/claim/', {
            'quantity': 1, 'expected_version': 2, 'client_request_id': 'perk-claim-inject1', 'total_quantity': 999,
        }, format='json')
        self.assertEqual(injected.status_code, 400)
        with store_context(self.store):
            card_class = card.__class__
            card_class.objects.filter(pk=card.pk).update(status=card_class.Status.FROZEN)
        frozen = owner.post(f'{url}{perk["id"]}/claim/', {
            **body, 'client_request_id': 'perk-claim-frozen1', 'quantity': 1, 'expected_version': 2,
        }, format='json')
        self.assertEqual(frozen.status_code, 400)
        self.assertEqual(frozen.data['errorCode'], 'STORE_CARD_PERK_UNAVAILABLE')
        with store_context(self.store):
            card_class.objects.filter(pk=card.pk).update(status=card_class.Status.ACTIVE)

        staff = self.staff_with_perk_permission()
        staff_client = self.client_for(staff, host='admin.esports.club')
        staff_list = staff_client.get('/api/admin/store-card-funding/perks/', {'card_id': card.pk})
        self.assertEqual(staff_list.status_code, 200, staff_list.data)
        version = staff_list.data['data']['perks'] and next(
            row['version'] for row in staff_list.data['data']['perks'] if row['id'] == perk['id'])

        # Staff lacking permission cannot redeem or extend.
        sale.clerk.admin_membership.roles.clear()
        unauth_staff = self.client_for(sale.clerk, host='admin.esports.club')
        denied = unauth_staff.post(f'/api/admin/store-card-funding/perks/{perk["id"]}/redeem/', {
            'quantity': 1, 'expected_version': version, 'client_request_id': 'perk-redeem-denied',
            'note': '无权限测试核销',
        }, format='json')
        self.assertEqual(denied.status_code, 403, denied.data)

        redeem_body = {'quantity': 1, 'expected_version': version, 'client_request_id': 'perk-redeem-00001',
                       'note': '已核对购卡凭证现场交付赠陪'}
        redeemed = staff_client.post(f'/api/admin/store-card-funding/perks/{perk["id"]}/redeem/', redeem_body, format='json')
        self.assertEqual(redeemed.status_code, 200, redeemed.data)
        self.assertEqual(redeemed.data['data']['redeemed_quantity'], 1)
        self.assertTrue(AdminAuditLog.objects.filter(resource='store-card-perk', request_body__action='redeem').exists())
        re_redeem = staff_client.post(f'/api/admin/store-card-funding/perks/{perk["id"]}/redeem/', redeem_body, format='json')
        self.assertTrue(re_redeem.data['replayed'])
        self.assertEqual(re_redeem.data['data']['redeemed_quantity'], 1)
        too_many = staff_client.post(f'/api/admin/store-card-funding/perks/{perk["id"]}/redeem/', {
            'quantity': 2, 'expected_version': redeemed.data['data']['version'], 'client_request_id': 'perk-redeem-00002',
            'note': '超出已申请份额的核销测试',
        }, format='json')
        self.assertEqual(too_many.status_code, 400)
        self.assertEqual(StoreCardPerkEvent.objects.filter(action='REDEEM').count(), 1)

        with store_context(self.store):
            self.assertRaises(DjangoValidationError, StoreCardPerkEvent.objects.all().update, note='篡改')
            event = StoreCardPerkEvent.objects.filter(action='REDEEM').first()
            self.assertRaises(DjangoValidationError, event.delete)

    def test_expired_window_requires_extend_and_extend_is_idempotent(self):
        sale, card = self.open_with_perks()
        with store_context(self.store):
            perk = card.perks.get(key='comp-2')
            StoreCardPerk.objects.filter(pk=perk.pk).update(expires_at=timezone.now() - timedelta(days=20))
            perk.refresh_from_db()
        owner = self.client_for(sale.boss)
        claim_url = f'/api/wallet/store-cards/{card.pk}/perks/{perk.pk}/claim/'
        expired = owner.post(claim_url, {'quantity': 1, 'expected_version': 1, 'client_request_id': 'perk-expired-claim1'},
                             format='json')
        self.assertEqual(expired.status_code, 400)
        self.assertEqual(expired.data['errorCode'], 'STORE_CARD_PERK_EXPIRED')
        listed = owner.get(f'/api/wallet/store-cards/{card.pk}/perks/').data['data']
        self.assertEqual(next(row['status'] for row in listed if row['id'] == perk.pk), 'EXPIRED')

        staff = self.staff_with_perk_permission()
        staff_client = self.client_for(staff, host='admin.esports.club')
        extend_body = {'days': 10, 'reason_source': 'PLATFORM', 'reason': '平台通知投递故障补偿顺延',
                       'expected_version': 1, 'client_request_id': 'perk-extend-00001'}
        extended = staff_client.post(f'/api/admin/store-card-funding/perks/{perk.pk}/extend/', extend_body, format='json')
        self.assertEqual(extended.status_code, 200, extended.data)
        self.assertEqual(extended.data['data']['status'], 'AVAILABLE')
        self.assertEqual(extended.data['data']['version'], 2)
        again = staff_client.post(f'/api/admin/store-card-funding/perks/{perk.pk}/extend/', extend_body, format='json')
        self.assertTrue(again.data['replayed'])
        self.assertEqual(again.data['data']['expires_at'], extended.data['data']['expires_at'])

        bad_days = staff_client.post(f'/api/admin/store-card-funding/perks/{perk.pk}/extend/', {
            **extend_body, 'days': True, 'client_request_id': 'perk-extend-bad-days1', 'expected_version': 2,
        }, format='json')
        self.assertEqual(bad_days.status_code, 400)
        now_claim = owner.post(claim_url, {'quantity': 1, 'expected_version': 2, 'client_request_id': 'perk-after-extend-1'},
                               format='json')
        self.assertEqual(now_claim.status_code, 200, now_claim.data)

    def test_window_timing_notice_fallback_and_wallet_untouched(self):
        # Wallet and wallet transactions are never touched by promised perks.
        with store_context(self.store):
            before_balances = list(Wallet.objects.order_by('pk').values_list('pk', 'balance'))
            before_tx_count = Transaction.objects.count()
        sale, card = self.open_with_perks()
        with store_context(self.store):
            after_balances = dict(Wallet.objects.values_list('pk', 'balance'))
            for pk, balance in before_balances:
                self.assertEqual(after_balances[pk], balance)
            self.assertEqual(Transaction.objects.count(), before_tx_count)
            self.assertEqual(card.principal_hundredths, OPENING_FEN * 10)
            first = card.perks.get(key='comp-2')
            self.assertIsNotNone(first.notified_at)
            delta = (first.expires_at - first.notified_at).total_seconds()
            self.assertAlmostEqual(delta, first.claim_window_days * 86400, delta=2)
            second = card.perks.get(key='gift-1')
            delta0 = (second.expires_at - second.notified_at).total_seconds()
            self.assertAlmostEqual(delta0, DEFAULT_CLAIM_WINDOW_DAYS * 86400, delta=2)

    def test_notice_undelivered_keeps_initial_window(self):
        from unittest.mock import patch
        with patch('wallet.store_card_perks.create_cycle_message', return_value=None):
            sale2 = self.seed_opening(self.store, bank=True, boss_id=820099, configuration_extra={'promised_perks': PERKS})
            with self.captureOnCommitCallbacks(execute=True):
                credit2 = self.credit(sale2, 'perk-opening-credit-2')
        card2 = credit2.receipt.card
        with store_context(self.store):
            rows = list(StoreCardPerk.objects.filter(card_id=card2.pk))
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertIsNone(row.notified_at)
                self.assertEqual(row.expires_at, row.available_at + timedelta(days=row.claim_window_days))

    def test_claimed_share_redeemable_after_expiry_fully_redeemed_extend_and_account_change(self):
        sale, card = self.open_with_perks()
        owner = self.client_for(sale.boss)
        base_url = f'/api/wallet/store-cards/{card.pk}/perks/'
        claimed = owner.post(f'{base_url}{card.perks.get(key="comp-2").pk}/claim/', {
            'quantity': 1, 'expected_version': 1, 'client_request_id': 'perk-partial-claim1',
        }, format='json').data['data']
        pid = claimed['id']
        with store_context(self.store):
            StoreCardPerk.objects.filter(pk=pid).update(expires_at=timezone.now() - timedelta(days=1))
        # After expiry new claim is rejected, but already-claimed share can still be redeemed.
        new_claim = owner.post(f'{base_url}{pid}/claim/', {
            'quantity': 1, 'expected_version': claimed['version'], 'client_request_id': 'perk-after-expire-new1',
        }, format='json')
        self.assertEqual(new_claim.status_code, 400)
        self.assertEqual(new_claim.data['errorCode'], 'STORE_CARD_PERK_EXPIRED')

        staff = self.staff_with_perk_permission()
        staff_client = self.client_for(staff, host='admin.esports.club')
        redeem = staff_client.post(f'/api/admin/store-card-funding/perks/{pid}/redeem/', {
            'quantity': 1, 'expected_version': claimed['version'], 'client_request_id': 'perk-exp-redeem-01',
            'note': '过期前已申请份额按凭证核销',
        }, format='json')
        self.assertEqual(redeem.status_code, 200, redeem.data)
        self.assertEqual(redeem.data['data']['redeemed_quantity'], 1)

        # Redeem remaining two shares after re-opening window via claim to reach fully redeemed.
        ext = staff_client.post(f'/api/admin/store-card-funding/perks/{pid}/extend/', {
            'days': 5, 'reason_source': 'STORE', 'reason': '门店原因恢复剩余份额申请期',
            'expected_version': redeem.data['data']['version'], 'client_request_id': 'perk-partial-ext-01',
        }, format='json')
        self.assertEqual(ext.status_code, 200, ext.data)
        version = ext.data['data']['version']
        for idx in range(2):
            c = owner.post(f'{base_url}{pid}/claim/', {
                'quantity': 1, 'expected_version': version,
                'client_request_id': f'perk-more-claim-00{idx}',
            }, format='json')
            self.assertEqual(c.status_code, 200, c.data)
            version = c.data['data']['version']
        r2 = staff_client.post(f'/api/admin/store-card-funding/perks/{pid}/redeem/', {
            'quantity': 2, 'expected_version': version, 'client_request_id': 'perk-final-redeem1',
            'note': '全部剩余份额一次核销完毕',
        }, format='json')
        self.assertEqual(r2.status_code, 200, r2.data)
        self.assertEqual(r2.data['data']['status'], 'REDEEMED')
        ext_done = staff_client.post(f'/api/admin/store-card-funding/perks/{pid}/extend/', {
            'days': 5, 'reason_source': 'STORE', 'reason': '全核销后再试顺延',
            'expected_version': r2.data['data']['version'], 'client_request_id': 'perk-after-done-ext',
        }, format='json')
        self.assertEqual(ext_done.status_code, 400)
        self.assertEqual(ext_done.data['errorCode'], 'STORE_CARD_PERK_ALREADY_REDEEMED')

        with store_context(self.store), self.assertRaises(PerkRuleError) as caught:
            claim_store_card_perk(account=sale.boss, card_id=card.pk, perk_id=pid, quantity=1,
                                  expected_version=r2.data['data']['version'], client_request_id='perk-cycle-check1',
                                  token_business_cycle=999999)
        self.assertEqual(caught.exception.code, 'STORE_CARD_PERK_ACCOUNT_CHANGED')

        self.assertEqual(staff_client.get('/api/admin/store-card-funding/perks/', {'card_id': 999999}).status_code, 404)
        sale.clerk.admin_membership.roles.clear()
        no_perm_client = self.client_for(sale.clerk, host='admin.esports.club')
        self.assertEqual(no_perm_client.get('/api/admin/store-card-funding/perks/', {'card_id': card.pk}).status_code, 403)

    def test_opening_notice_callback_is_idempotent_and_records_audit(self):
        sale = self.seed_opening(self.store, bank=True, configuration_extra={'promised_perks': PERKS})
        with self.captureOnCommitCallbacks() as callbacks:
            credit = self.credit(sale, 'perk-callback-credit-01')
        card_id = credit.receipt.card_id
        opening_cbs = [cb for cb in callbacks if getattr(cb, '__name__', '') == 'deliver_opening_notice']
        self.assertEqual(len(opening_cbs), 1)
        cb = opening_cbs[0]
        with store_context(self.store):
            cb()
            rows_after_first = list(StoreCardPerk.objects.filter(card_id=card_id).order_by('pk'))
            cb()
            rows_after_second = list(StoreCardPerk.objects.filter(card_id=card_id).order_by('pk'))
            self.assertEqual([r.expires_at for r in rows_after_second], [r.expires_at for r in rows_after_first])
            self.assertTrue(all(r.notified_at is not None for r in rows_after_second))
            self.assertEqual(Message.objects.filter(
                recipient_account_id=sale.boss.pk, title='店存卡承诺权益已可领取').count(), 1)
            self.assertEqual(StoreCardPerkEvent.objects.filter(perk__card_id=card_id, action='NOTIFY').count(), 2)

    def test_opening_notice_callback_failure_never_raises_or_shifts_window(self):
        sale = self.seed_opening(self.store, bank=True, configuration_extra={'promised_perks': PERKS})
        with patch('wallet.store_card_perks.create_cycle_message', side_effect=RuntimeError('channel boom')):
            with self.captureOnCommitCallbacks() as callbacks:
                credit = self.credit(sale, 'perk-callback-credit-02')
            cb = [c for c in callbacks if getattr(c, '__name__', '') == 'deliver_opening_notice'][0]
            with self.assertLogs('wallet.store_card_perks', level='ERROR'):
                cb()
        with store_context(self.store):
            rows = list(StoreCardPerk.objects.filter(card_id=credit.receipt.card_id))
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertIsNone(row.notified_at)
                self.assertEqual(row.expires_at, row.available_at + timedelta(days=row.claim_window_days))
            self.assertEqual(StoreCardPerkEvent.objects.filter(action='NOTIFY').count(), 0)

    def test_tier_http_endpoints_save_draft_review_enable_cycle(self):
        from stores.models import PlatformAccount, PlatformRoleGrant
        base = {
            'name': 'HTTP 承诺权益卡档', 'opening_fen': OPENING_FEN, 'minimum_renewal_fen': 100,
            'principal_ceiling_fen': 900_000, 'price_rate': 95, 'eligible_service_ids': [11],
            'promised_perks': PERKS,
        }
        with store_context(self.store):
            editor = self.staff_with_perk_permission()
            role = AdminRole.objects.create(code='perk_dict_editor', name='卡档编辑', permissions=['dictionary:edit'])
            editor.admin_membership.roles.add(role)
        editor_client = self.client_for(editor, host='admin.esports.club')
        saved = editor_client.post('/api/admin/store-card-funding/tiers/', {
            'configuration': base, 'expected_version': 0,
        }, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        tier = saved.data['data']
        self.assertEqual(tier['review'], 'PENDING')
        self.assertEqual(tier['promised_perks'][0]['claim_window_days'], 180)
        self.assertEqual(tier['promised_perks'][1]['claim_window_days'], 90)

        listed = editor_client.get('/api/admin/store-card-funding/tiers/')
        self.assertEqual(listed.status_code, 200)
        self.assertTrue(any(row['id'] == tier['id'] for row in listed.data['data']['results']))

        # Cannot enable before platform review approval.
        early_enable = editor_client.post(f'/api/admin/store-card-funding/tiers/{tier["id"]}/enable/', {
            'enabled': True, 'expected_version': tier['version'],
        }, format='json')
        self.assertEqual(early_enable.status_code, 400)

        # Staff without dictionary:edit cannot save draft.
        with store_context(self.store):
            from stores.tests_foundation import admin
            plain = admin('perk-no-edit-staff', super_admin=False)
            plain.admin_membership.roles.clear()
            plain.admin_membership.roles.add(AdminRole.objects.create(
                code='only_perk_role', name='仅交付', permissions=['engagement:fulfill']))
        denied = self.client_for(plain, host='admin.esports.club').post(
            '/api/admin/store-card-funding/tiers/', {'configuration': base, 'expected_version': 0}, format='json')
        self.assertEqual(denied.status_code, 403, denied.data)

        # Platform role without stores:manage cannot review.
        finance_account = PlatformAccount(username='card-tier-finance', phone='13800007777', is_phone_verified=True)
        finance_account.set_password('platform-password')
        finance_account.save()
        PlatformRoleGrant.objects.create(account=finance_account, role='FINANCE', scope_slug='*')
        from stores.platform_auth import issue_tokens
        finance_client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=f"Bearer {issue_tokens(finance_account, 'SMS', finance_account.phone)[0]}")
        self.assertEqual(finance_client.post(
            f'/api/admin/platform/store-management/{self.store.pk}/store-card-tiers/review',
            {'tier_id': tier['id'], 'expected_version': tier['version'], 'decision': 'APPROVED', 'reason': '审核承诺权益卡档'},
            format='json').status_code, 403)

        reviewed = self.platform_client().post(
            f'/api/admin/platform/store-management/{self.store.pk}/store-card-tiers/review',
            {'tier_id': tier['id'], 'expected_version': tier['version'], 'decision': 'APPROVED', 'reason': '核对承诺权益条款无误'},
            format='json')
        self.assertEqual(reviewed.status_code, 200, reviewed.data)
        self.assertEqual(reviewed.data['data']['review'], 'APPROVED')

        enabled = editor_client.post(f'/api/admin/store-card-funding/tiers/{tier["id"]}/enable/', {
            'enabled': True, 'expected_version': reviewed.data['data']['version'],
        }, format='json')
        self.assertEqual(enabled.status_code, 200, enabled.data)
        self.assertTrue(enabled.data['data']['enabled'])
