"""Matured order through the real task, role APIs and wallet ledger."""
from datetime import timedelta
from unittest.mock import call, patch

from django.test import override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from club_accounts.tokens import issue_account_tokens
from engagement.models import ConsumptionConfirmation
from engagement.tasks import confirm_due_consumption
from orders.models import Order
from orders.tests import test_release_flow as flow
from wallet.models import ProviderReport, SettlementClockEvidence, SystemConfig, Transaction, WALLET_COIN_UNITS_KEY, Wallet


SERVICE_FUNDING_SETTINGS = dict(
    ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    ORDINARY_SERVICE_FUNDING_ENABLED=True,
    BOSS_FUNDING_SELECTION_ENABLED=False,
)

PLATFORM_FEE_SETTLEMENT_SETTINGS = dict(
    **SERVICE_FUNDING_SETTINGS,
    PLATFORM_IDENTITY_ENABLED=True,
    ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
)

PLATFORM_FUNDING_SETTINGS = dict(
    BOSS_FUNDING_SELECTION_ENABLED=True,
    ORDINARY_SERVICE_FUNDING_ENABLED=True,
    ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    PLATFORM_IDENTITY_ENABLED=True,
    PLATFORM_PASS_REPAYMENT_ENABLED=True,
    NEGOTIATION_PROPOSAL_ENABLED=True,
    NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
)

DISCOUNT_SETTLEMENT_SETTINGS = dict(
    **PLATFORM_FUNDING_SETTINGS,
    DISCOUNT_OPTIONS_PREVIEW_ENABLED=True,
    DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
    ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
)


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class MaturedSettlementRealTest(APITestCase):
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    new_order = flow.ReleaseFlowTest.new_order
    finish = flow.ReleaseFlowTest.finish

    def setUp(self):
        flow.ReleaseFlowTest.setUp(self)
        # This suite exercises settlement, not the cash-deposit entry gate.
        # Its historical default profile is now below the store's cash target.
        profile = self.provider.escort_profile
        profile.deposit_paid = profile.effective_deposit_required
        profile.save(update_fields=['deposit_paid'])

    @staticmethod
    def make_historical(order, report):
        completed = timezone.now() - timedelta(hours=74)
        submitted = completed + timedelta(minutes=10)
        Order.objects.filter(pk=order.pk).update(completed_at=completed, report_ready_at=submitted,
                                                  consumption_ready_at=submitted + timedelta(hours=72))
        ProviderReport.objects.filter(pk=report.pk).update(submitted_at=submitted)
        report.refresh_from_db()
        from engagement.test_confirmation_realtime import attest_legacy_report
        attest_legacy_report(order, report, submitted_at=submitted)

    def test_order_matures_once_and_all_roles_see_settlement(self):
        order = self.new_order()
        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)

        # The order and report were produced by the real APIs above. In this
        # isolated test database, date them as a coherent historical order;
        # the real task and real current clock decide whether it is due.
        self.make_historical(order, report)
        self.assertEqual(confirm_due_consumption(), 1)
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertIsNotNone(order.consumption_confirmed_at)
        self.assertEqual(ConsumptionConfirmation.objects.filter(order=order).count(), 1)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 8000)
        self.assertEqual(order.transactions.filter(tx_type='INCOME', amount__gt=0).count(), 1)
        self.assertEqual(sum(order.transactions.values_list('amount', flat=True)), 0)

        for user in (self.boss, self.provider):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.accounts[user.pk])[0])
            detail = self.ok(client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertIsNotNone(detail['settled_at'])
            self.assertIsNotNone(detail['consumption_confirmed_at'])
            self.assertEqual(detail['settlement_status'], 'SETTLED')
        self.login(self.admin)
        admin_detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual(admin_detail['settlement_status'], 'SETTLED')
        self.assertIsNotNone(admin_detail['consumption_confirmed_at'])
        self.assertTrue(Transaction.objects.filter(order=order, tx_type='INCOME', amount=8000).exists())

    def test_order_price_contract_changes_on_all_three_surfaces_and_keeps_old_receipts(self):
        from django.db.models import F
        from wallet.models import get_platform_wallet
        from wallet.services import get_wallet

        self.ok(self.recharge())
        self.login(self.boss)
        payload = {'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
                   'support_contact_id': self.card.pk, 'client_request_id': 'original-order-pricing'}
        created = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
        order = Order.objects.get(pk=created['id'])
        old_posting = order.transactions.get(tx_type=Transaction.TxType.PAY)
        self.assertEqual((created['amount'], old_posting.amount, old_posting.coin_units_per_coin), (10000, -10000, 10))

        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=True):
            SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
            ids = [get_platform_wallet().pk, *(get_wallet(account=self.accounts[user.pk], user=user).pk
                                             for user in (self.boss, self.provider))]
            Wallet.objects.filter(pk__in=ids).update(
                coin_units_per_coin=100, balance=F('balance') * 10, total_recharge=F('total_recharge') * 10,
                total_gift=F('total_gift') * 10, frozen_amount=F('frozen_amount') * 10,
            )
            self.service.price, self.service.commission_rate = 150, 7
            self.service.save(update_fields=['price', 'commission_rate'])
            native_payload = {**payload, 'client_request_id': 'hundredths-order-pricing',
                              'coin_units_per_coin': 100, 'expected_amount': 1500}
            native = self.ok(self.client.post('/api/orders/create/', native_payload, format='json'))
            self.assertEqual((native['amount'], native['coin_units_per_coin'], native['payment']['coin_units_per_coin']),
                             (1500, 100, 100))
            native_order = Order.objects.get(pk=native['id'])
            self.assertEqual((native_order.amount, native_order.transactions.get(tx_type=Transaction.TxType.PAY).amount),
                             (150, -1500))
            for user in (self.boss, self.provider, self.admin):
                self.login(user)
                path = '/api/admin/orders/' if user == self.admin else '/api/orders/orders/'
                with self.subTest(user=user.pk):
                    detail = self.ok(self.client.get(f'{path}{order.pk}/'))
                    listing = self.ok(self.client.get(path))
                    if isinstance(listing, dict):
                        listing = listing['list']
                    item = next(row for row in listing if row['id'] == order.pk)
                    for row in (detail, item):
                        self.assertEqual(row['coin_units_per_coin'], 100)
                        self.assertEqual((row['amount'], row['original_amount'], row['unit_price_snapshot']),
                                         (100000, 100000, 100000))
                        if user == self.provider:
                            self.assertNotIn('boss_discount', row)
                            self.assertNotIn('coupon_discount', row)
                        else:
                            self.assertEqual((row['boss_discount'], row['coupon_discount']), (0, 0))
                    native_item = next(row for row in listing if row['id'] == native_order.pk)
                    self.assertEqual((native_item['amount'], native_item['coin_units_per_coin']), (1500, 100))
                    if user == self.provider:
                        self.assertEqual(native_item['expected_income'], 1395)
            self.login(self.boss)
            replay = self.client.post('/api/orders/create/', payload, format='json')
            self.assertEqual(replay.data['errorCode'], 'FUND_ALREADY_PROCESSED', replay.data)
            self.assertEqual(replay.data['fundResult']['data'], created)
            self.assertEqual(self.client.post('/api/orders/create/', native_payload, format='json')
                             .data['fundResult']['data'], native)

            self.login(self.admin)
            refund_path = f'/api/admin/orders/{native_order.pk}/refund'
            draft = self.ok(self.client.get(f'{refund_path}-preview/', {
                'refund_amount': 1500, 'coin_units_per_coin': 100,
            }))
            self.assertEqual((draft['refund_amount'], draft['remaining_amount'], draft['coin_units_per_coin']),
                             (1500, 1500, 100))
            request = {
                'reason': '核对三端原路返款展示', 'client_request_id': 'hundredths-order-refund',
                'plan_token': draft['plan_token'],
                'refund_amount': 1500, 'coin_units_per_coin': 100,
            }
            damaged = self.client.post(f'{refund_path}/', {**request, 'refund_amount': 1499}, format='json')
            self.assertNotEqual(damaged.data['code'], 0)
            self.assertFalse(native_order.refund_records.exists())
            self.ok(self.client.post(f'{refund_path}/', request, format='json'))
            self.ok(self.client.post(f'{refund_path}/', request, format='json'))
            conflict = self.client.post(f'{refund_path}/', {**request, 'coin_units_per_coin': 20}, format='json')
            self.assertEqual((conflict.data['code'], conflict.data['errorCode']), (409, 'REFUND_REQUEST_CONFLICT'))
            credit = native_order.transactions.get(tx_type=Transaction.TxType.REFUND)
            self.assertEqual((credit.amount, credit.coin_units_per_coin), (1500, 100))
            for user in (self.boss, self.admin):
                self.login(user)
                path = '/api/admin/orders/' if user == self.admin else '/api/orders/orders/'
                summary = self.ok(self.client.get(f'{path}{native_order.pk}/'))['refund_summary']
                self.assertEqual((summary['coin_units_per_coin'], summary['amount'], summary['remaining_amount']),
                                 (100, 1500, 0))
                self.assertEqual(summary['records'][0]['amount'], 1500)
                self.assertEqual(summary['records'][0]['wallet_credit'],
                                 {'amount': 1500, 'coin_units_per_coin': 100, 'transaction_id': credit.pk})

            from orders.notifier import _notify_order_update
            from orders.tests.test_report_realtime import RecordingLayer

            layer = RecordingLayer()
            with patch('orders.notifier.get_channel_layer', return_value=layer):
                _notify_order_update(order)
            notices = dict(layer.sent)
            for user in (self.boss, self.provider):
                scoped = notices[f'account_{self.accounts[user.pk].pk}']['data']
                self.assertEqual((scoped['amount'], scoped['coin_units_per_coin']), (100000, 100))
                self.assertEqual('boss_discount' in scoped, user == self.boss)
            self.assertEqual(notices['operators']['data']['amount'], 100000)

        order.refresh_from_db()
        old_posting.refresh_from_db()
        self.assertEqual((order.amount, old_posting.amount, old_posting.coin_units_per_coin), (10000, -10000, 10))
        self.assertEqual(order.transactions.filter(tx_type=Transaction.TxType.PAY).count(), 1)

    def test_admin_refund_confirmation_keeps_an_outstanding_legacy_quote(self):
        order = self.new_order()
        self.login(self.admin)
        path = f'/api/admin/orders/{order.pk}/refund'
        original = self.ok(self.client.get(f'{path}-preview/', {'refund_amount': 10000}))
        self.assertEqual(original['refund_amount'], 10000)
        request = {'reason': '核对上个版本的原确认', 'client_request_id': 'legacy-refund-confirmation',
                   'plan_token': original['plan_token'], 'refund_amount': 10000}
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=True):
            SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
            fresh = self.ok(self.client.get(f'{path}-preview/'))
            self.assertEqual((fresh['refund_amount'], fresh['coin_units_per_coin']), (100000, 100))
            self.ok(self.client.post(f'{path}/', request, format='json'))
            self.ok(self.client.post(f'{path}/', request, format='json'))
        refund = order.refund_records.get()
        self.assertEqual((refund.amount, refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin),
                         (10000, 10000, 10))

    def test_order_operation_retry_keeps_its_confirmed_pricing_unit(self):
        order = self.new_order()
        self.login(self.provider)

        def operate(action, field):
            return self.ok(self.client.post(f'/api/orders/orders/{order.pk}/{action}/', {
                field: flow.screenshot(), 'client_request_id': f'pricing-unit-{action}',
            }, format='multipart'))

        started = operate('start', 'entry_image')
        self.assertEqual(started['amount'], 10000)
        self.assertNotIn('coin_units_per_coin', started)
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=True):
            SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
            replayed_start = operate('start', 'entry_image')
            self.assertTrue(replayed_start['request_replayed'])
            self.assertEqual(replayed_start['amount'], 10000)
            self.assertNotIn('coin_units_per_coin', replayed_start)
            completed = operate('complete', 'completion_image')
            self.assertEqual((completed['amount'], completed['coin_units_per_coin']), (100000, 100))
        replayed_completion = operate('complete', 'completion_image')
        self.assertTrue(replayed_completion['request_replayed'])
        self.assertEqual((replayed_completion['amount'], replayed_completion['coin_units_per_coin']), (100000, 100))

    def _selected_two_person_order(self, *, coin_units_per_coin=100, deposit_modes=('CASH', 'CASH'), complete=True,
                                   first_recharge=0):
        from club_accounts.services import get_or_create_account_for_legacy_user
        from orders.tests.factories import make_provider
        from wallet.models import get_platform_wallet, new_wallet_coin_units
        from wallet.services import get_wallet

        second = make_provider(deposit_mode='CASH', wechat_avatar_legacy_exempt=True)
        self.accounts[second.pk] = get_or_create_account_for_legacy_user(second)
        for provider, deposit_mode in zip((self.provider, second), deposit_modes, strict=True):
            profile = provider.escort_profile
            profile.account = self.accounts[provider.pk]
            profile.deposit_mode = deposit_mode
            profile.deposit_paid = profile.effective_deposit_required if deposit_mode == 'CASH' else 0
            profile.save(update_fields=['account', 'deposit_mode', 'deposit_paid'])
            if self.service.game_category_id:
                profile.service_items.add(self.service)
            wallet = get_wallet(account=profile.account, user=provider)
            Wallet.objects.filter(pk=wallet.pk).update(coin_units_per_coin=coin_units_per_coin)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=coin_units_per_coin)
        self.service.billing_provider_count = self.service.fulfillment_provider_count = 2
        self.service.price, self.service.commission_rate = 150, 7
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count', 'price', 'commission_rate'])
        native_book = new_wallet_coin_units() == 100
        if native_book:
            buyer = get_wallet(account=self.accounts[self.boss.pk], user=self.boss)
            self.assertEqual((buyer.balance, buyer.transactions.count()), (0, 0))
            Wallet.objects.filter(pk=buyer.pk).update(coin_units_per_coin=100)
            self.login(self.admin)
            if first_recharge:
                self.ok(self.client.post('/api/admin/wallets/recharge/', {
                    'account_id': buyer.account_id, 'amount': first_recharge, 'gift_amount': 0,
                    'coin_units_per_coin': 100, 'trade_no': 'double-native-first-lot',
                    'proof_image': flow.screenshot(), 'client_request_id': 'double-native-first-recharge',
                }, format='multipart'))
            self.ok(self.client.post('/api/admin/wallets/recharge/', {
                'account_id': buyer.account_id, 'amount': 200000, 'gift_amount': 10000,
                'coin_units_per_coin': 100, 'trade_no': 'double-native-receipt',
                'proof_image': flow.screenshot(), 'client_request_id': 'double-native-recharge',
            }, format='multipart'))
        else:
            self.ok(self.recharge())
        if coin_units_per_coin == 100 and not native_book:
            Wallet.objects.filter(account=self.accounts[self.boss.pk]).update(
                coin_units_per_coin=100, balance=210000, total_recharge=200000, total_gift=10000,
            )
        self.login(self.boss)
        data = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_ids': [self.accounts[self.provider.pk].pk, self.accounts[second.pk].pk],
            'support_contact_id': self.card.pk, 'client_request_id': 'precise-double-service',
        }, format='json'))
        order = Order.objects.get(pk=data['id'])
        self.assertEqual((order.amount, order.original_amount), (300, 300))
        self.assertEqual(list(order.providers.values_list('settlement_base', 'commission_rate')), [(150, 7), (150, 7)])
        self.service.commission_rate = 19
        self.service.save(update_fields=['commission_rate'])
        for action, image in (('start', 'entry_image'), ('complete', 'completion_image')):
            if action == 'complete' and not complete:
                break
            for provider in (self.provider, second):
                self.login(provider)
                self.ok(self.client.post(f'/api/orders/orders/{order.pk}/{action}/',
                    {image: flow.screenshot()}, format='multipart'))
        return order, second, shop

    def _start_precise_team_refund(self, *, first_recharge=0, charge=200):
        from engagement.models import DefaultPaymentSource
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        order, second, shop = self._selected_two_person_order(complete=False, first_recharge=first_recharge)
        self.assertEqual((order.precise_settlement.payment.amount, order.precise_settlement.coin_units_per_coin), (-3000, 100))
        first_account, second_account = (self.accounts[provider.pk].pk for provider in (self.provider, second))
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [first_account],
            'reason': '第一席停止服务', 'client_request_id': 'first-seat-refund-case',
        }, format='json'))
        admin_path = f'/api/admin/aftersales/{case["id"]}'
        query = {'refund_units': 200, 'coin_units_per_coin': 100}
        preview = self.ok(self.client.get(f'{admin_path}/negotiation-preview/', query))
        self.assertEqual(preview['provider_terms'], [{'account_id': first_account, 'original_income_units': 1395,
            'retained_units': 1395 - charge, 'burden_units': charge, 'additional_units': 0}])
        proposal = self.ok(self.client.post(f'{admin_path}/negotiation-proposal/', {
            'request_id': 'first-seat-refund-proposal', 'expected_version': 0,
            'explanation': '第一席退回两个店币', 'provider_terms': [{'account_id': first_account, 'retained_units': 1395 - charge}],
            **query,
        }, format='json'))
        user_path = f'/api/orders/orders/{order.pk}/negotiation-proposal/'
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(user_path, {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        execute = f'{admin_path}/negotiation-execution/'
        payload = {'proposal_id': proposal['id'], 'client_request_id': 'first-seat-refund-execute'}
        receipt = self.ok(self.client.post(execute, payload, format='json'))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.provider_account_id),
                         ('IN_SERVICE', 'PARTIALLY_REFUNDED', second_account))
        self.assertEqual(list(order.providers.filter(released_at__isnull=True).values_list('provider_account_id', flat=True)),
                         [second_account])
        sources = DefaultPaymentSource.objects.filter(snapshot__order=order).order_by('allocation_id')
        expected_sources = [(first_recharge, 200), (3000 - first_recharge, 0)] if first_recharge else [(3000, 200)]
        self.assertEqual(list(sources.values_list('amount', 'refunded_amount')), expected_sources)
        self.assertEqual(self.ok(self.client.post(execute, payload, format='json')), receipt)
        self.assertEqual(order.transactions.filter(tx_type='REFUND', amount=200, coin_units_per_coin=100).count(), 1)
        return order, second, shop, case['id'], payload, receipt

    def _aftersale_finance_client(self, *, scope_slug=None):
        from stores.context import resolve_store
        from stores.models import PlatformAccount, PlatformRoleGrant, Store
        from stores.platform_auth import issue_tokens

        store = resolve_store()
        Store.objects.filter(pk=store.pk).update(initialized_at=timezone.now())
        finance = PlatformAccount(username='after-sale-finance', phone='13800009960', is_phone_verified=True)
        finance.set_password('test-only-finance-password')
        finance.save()
        grant = PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug=scope_slug or store.slug)
        client = APIClient(HTTP_HOST='admin.esports.club',
            HTTP_AUTHORIZATION='Bearer ' + issue_tokens(finance, 'SMS', finance.phone)[0])
        return store.slug, client, grant

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ALLOWED_HOSTS=['*'])
    def test_aftersale_withdrawal_hold_blocks_only_the_target_until_case_closes(self):
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        order, second, _ = self._selected_two_person_order(complete=False)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'wallet:adjust', 'withdraw:view', 'withdraw:audit']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        first_account, second_account = (self.accounts[provider.pk].pk for provider in (self.provider, second))
        for account_id in (first_account, second_account):
            wallet = Wallet.objects.get(account_id=account_id)
            self.ok(self.client.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {
                'amount': 1000000, 'coin_units_per_coin': 100, 'remark': '隔离测试钱包余额',
                'client_request_id': f'withdraw-hold-balance-{account_id}',
            }, format='json'))

        def withdraw(provider, key='withdraw-during-aftersale-hold'):
            self.login(provider)
            quote = self.ok(self.client.get('/api/wallet/withdraw/', {
                'amount': 100000, 'coin_units_per_coin': 100}))
            return self.client.post('/api/wallet/withdraw/', {
                'amount': 100000, 'coin_units_per_coin': 100,
                'expected_config_version': quote['config_version'],
                'expected_tax_rate': quote['tax_rate'],
                'expected_tax_amount': quote['tax_amount'],
                'expected_actual_amount': quote['actual_amount'],
                'payee_method': 'WECHAT', 'payee_account': 'isolated-hold-payee',
                'payee_name': '隔离测试', 'client_request_id': key,
            }, format='json')

        previous = self.ok(withdraw(self.provider, 'pending-before-hold'))['request']['id']
        approved = self.ok(withdraw(self.provider, 'initial-approved-before-hold'))['request']['id']
        self.login(self.admin)
        claims = {}
        for withdrawal in (previous, approved):
            claims[withdrawal] = self.ok(self.client.post(f'/api/admin/withdrawals/{withdrawal}/claim/'))['claimed_at']
        initial_review = '/api/admin/withdrawals/{}/approve/'
        self.ok(self.client.post(initial_review.format(approved), {'expected_claimed_at': claims[approved]}, format='json'))
        slug, finance, _ = self._aftersale_finance_client()
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [first_account],
            'reason': '第一席履约争议核对中', 'client_request_id': 'withdraw-hold-case',
        }, format='json'))
        case_path = f'/api/admin/aftersales/{case["id"]}'
        holds = case_path + '/withdrawal-holds/'
        body = {'provider_account_id': first_account, 'reason': '线下核对期间暂缓提现',
                'client_request_id': 'first-seat-withdrawal-hold'}
        self.assertEqual(self.client.post(holds, body, format='json').status_code, 403)
        role.permissions = [*role.permissions, 'aftersale:withdraw_hold']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        self.assertNotEqual(self.client.post(holds, {**body, 'provider_account_id': second_account},
                                             format='json').data['code'], 0)
        stale = self.client.post(holds, {**body, 'case_request_id': 'different-case-episode'}, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)
        opened_at = case['created_at']
        stale_date = self.client.post(holds, {**body, 'case_request_id': 'withdraw-hold-case',
            'case_opened_at': '2026-01-01T00:00:00+08:00'}, format='json')
        self.assertEqual(stale_date.status_code, 409, stale_date.data)
        hold = self.ok(self.client.post(holds, {**body, 'case_request_id': 'withdraw-hold-case',
            'case_opened_at': opened_at}, format='json'))
        self.assertEqual(self.ok(self.client.post(holds, body, format='json')), hold)
        self.assertEqual(self.client.post(holds, {**body, 'reason': '另一个操作理由'}, format='json').status_code, 409)
        self.assertTrue(hold['active'])
        self.assertEqual(hold['provider_account_id'], first_account)
        self.assertTrue(self.ok(self.client.get(f'/api/admin/withdrawals/{previous}/'))['withdrawal_restricted'])
        initial_block = self.client.post(initial_review.format(previous), {'expected_claimed_at': claims[previous]}, format='json')
        self.assertEqual((initial_block.status_code, initial_block.data['errorCode']), (409, 'WITHDRAWAL_AFTERSALE_HOLD'))
        platform_path = f'/api/admin/platform/withdrawals/{slug}'
        review_path = f'{platform_path}/{approved}/approve'
        review_body = {'client_request_id': 'platform-review-hold'}
        final_block = finance.post(review_path, review_body, format='json')
        self.assertEqual((final_block.status_code, final_block.data['errorCode']), (409, 'WITHDRAWAL_AFTERSALE_HOLD'))
        queue = self.ok(finance.get(platform_path))['results']
        item = next(item for item in queue if item['id'] == approved)
        self.assertTrue(item['withdrawal_restricted'])
        self.assertIsNone(item['payee_account'])
        denied = withdraw(self.provider)
        self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'WITHDRAWAL_AFTERSALE_HOLD'))
        self.assertEqual(self.ok(self.client.get('/api/wallet/withdraw/'))['can_withdraw'], False)
        self.assertEqual((Wallet.objects.get(account_id=first_account).balance,
                          Wallet.objects.get(account_id=first_account).frozen_amount), (800000, 200000))
        self.ok(withdraw(second))
        self.login(self.admin)
        self.ok(self.client.post(case_path + '/resolve/', {'resolution': '线下核对已完成'}, format='json'))
        self.assertFalse(self.ok(self.client.post(holds, body, format='json'))['active'])
        self.ok(self.client.post(initial_review.format(previous), {'expected_claimed_at': claims[previous]}, format='json'))
        self.assertEqual(self.ok(finance.post(review_path, review_body, format='json'))['status'], 'PLATFORM_APPROVED')
        self.ok(withdraw(self.provider))

    def _prepare_settled_income_adjustment(self, *, compensation=False, award=300):
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        order, second, _ = self._selected_two_person_order(complete=False)
        first_account = self.accounts[self.provider.pk].pk
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'aftersale:income_adjustment', 'wallet:adjust']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [first_account],
            'reason': '记录本单的原服务售后', 'client_request_id': 'offline-adjustment-original-case',
        }, format='json'))
        case_path = f'/api/admin/aftersales/{case["id"]}'
        self.ok(self.client.post(case_path + '/resolve/', {'resolution': '已记录原案，服务继续'}, format='json'))
        for provider in (self.provider, second):
            self.login(provider)
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/',
                                     {'completion_image': flow.screenshot()}, format='multipart'))
        for provider in (self.provider, second):
            self._approve_precise_report(order, provider)
        confirm_due_consumption()
        wallet = Wallet.objects.get(account_id=first_account)
        original = order.transactions.get(wallet=wallet, tx_type='INCOME')
        self.assertEqual((wallet.balance, original.amount), (1395, 1395))
        before_count = order.transactions.count()
        submit = case_path + ('/compensations/' if compensation else '/income-adjustments/')
        choices = self.ok(self.client.get(case_path + '/income-adjustment-sources/'))
        self.assertEqual([(row['provider_account_id'], row['income_transaction_id'], row['recoverable_amount'])
                          for row in choices], [(first_account, original.pk, 1395)])
        body = {'provider_account_id': first_account, 'income_transaction_id': original.pk,
                'amount': 205, 'coin_units_per_coin': 100, 'offline_reference': 'OFFLINE-CASE-20261129-A',
                'reason': '线下核对完成，按实际差额追回', 'client_request_id': 'offline-adjustment-application'}
        if compensation:
            body['amount'] = award
        pending = self.ok(self.client.post(submit, body, format='json'))
        self.assertEqual(pending['status'], 'PENDING')
        self.assertEqual(self.ok(self.client.post(submit, body, format='json')), pending)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 1395)
        self.assertEqual(self.client.post(submit, {**body, 'amount': 206}, format='json').status_code, 409)

        return order, wallet, original, before_count, case_path, submit, body, pending

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ALLOWED_HOSTS=['*'])
    def test_compensation_pays_buyer_once_from_the_approved_debit(self):
        from engagement.models import PointFundingLot
        from orders.tests.test_order_reconciliation import read
        from stores.context import resolve_store

        order, provider, income, _, path, submit, body, pending = self._prepare_settled_income_adjustment(compensation=True)
        buyer = Wallet.objects.get(account_id=order.customer_account_id)
        before = buyer.balance
        self.assertEqual(pending['customer_account_id'], buyer.account_id)
        self.assertIsNone(pending['compensation_transaction_id'])
        self.assertEqual(self.client.post(path + '/income-adjustments/', body, format='json').status_code, 409)
        slug, finance, grant = self._aftersale_finance_client()
        queue = f'/api/admin/platform/aftersale-compensations/{slug}'
        review = f'{queue}/{pending["id"]}/review'
        decision = {'decision': 'APPROVE', 'reason': '核对赔付原凭证', 'client_request_id': 'compensate-once'}
        self.assertEqual(self.ok(finance.get(queue))['results'], [pending])
        self.assertEqual(finance.post(review.replace('compensations', 'adjustments'), decision, format='json').status_code, 404)
        Wallet.objects.filter(pk=buyer.pk).update(is_active=False)
        self.assertEqual(finance.post(review, decision, format='json').status_code, 409)
        provider.refresh_from_db()
        self.assertEqual(provider.balance, 1395)
        Wallet.objects.filter(pk=buyer.pk).update(is_active=True)
        result = self.ok(finance.post(review, decision, format='json'))
        self.assertEqual(self.ok(finance.post(review, decision, format='json')), result)
        self.assertEqual(self.ok(self.client.post(submit, body, format='json')), result)
        self.assertEqual(finance.post(review, {**decision, 'client_request_id': 'another'}, format='json').status_code, 409)
        provider.refresh_from_db(); buyer.refresh_from_db()
        debit = provider.transactions.get(pk=result['adjustment_transaction_id'])
        credit = buyer.transactions.get(pk=result['compensation_transaction_id'])
        lot = PointFundingLot.objects.get(pk=result['compensation_lot_id'], account_id=buyer.account_id)
        self.assertEqual((provider.balance, debit.amount, buyer.balance, credit.amount, lot.kind, lot.remaining),
                         (1095, -300, before + 300, 300, 'COMPENSATION', 300))
        proof, = read(resolve_store(), order_id=order.pk)['adjustments']
        self.assertEqual((proof['income'], proof['debit'], proof['compensation_credit'], proof['collected']),
                         (income.pk, debit.pk, credit.pk, 300))
        with override_settings(BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                               ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                               PLATFORM_PASS_REPAYMENT_ENABLED=True):
            self.service.fulfillment_provider_count = self.service.billing_provider_count = 1
            self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
            self.login(self.boss)
            payload = {'service_id': self.service.pk, 'provider_id': provider.account_id, 'support_contact_id': self.card.pk,
                       'coin_units_per_coin': 100, 'expected_amount': 1500, 'compensation_balance_amount': 300,
                       'client_request_id': 'spend-approved-compensation'}
            paid = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
            purchase = Order.objects.get(pk=paid['id'])
            evidence = read(resolve_store(), order_id=purchase.pk)
            source, = [r for r in evidence['sources'] if r['kind'] == 'COMPENSATION']
            self.assertEqual((source['adjustment'], source['collection']), (credit.pk, debit.pk))
            self.assertNotIn('payment.compensation.collection', evidence['ledger']['unknown'])
            lot.refresh_from_db()
            self.assertEqual(lot.remaining, 0)
            from orders.compensation import promotion_sources
            self.assertFalse(promotion_sources(purchase.funding_allocations.all(), buyer.pk))
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=1)
            mismatch = read(resolve_store(), order_id=purchase.pk)
            self.assertIn('payment.compensation.collection', mismatch['ledger']['unknown'])
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=0)
            self.login(self.admin)
            url = f'/api/admin/orders/{purchase.pk}'
            preview = self.ok(self.client.get(url + '/refund-preview/'))
            self.ok(self.client.post(url + '/refund/', {'reason': '核对原赔付批次退回', 'plan_token': preview['plan_token'],
                'client_request_id': 'return-approved-compensation'}, format='json'))
            lot.refresh_from_db(); buyer.refresh_from_db(); provider.refresh_from_db()
            self.assertEqual((lot.remaining, buyer.balance, provider.balance), (300, before + 300, 1095))
            self.assertEqual(purchase.precise_settlement.shop_income, 285)
        Transaction.objects.filter(pk=debit.pk).update(balance_after=debit.balance_after + 1)
        self.assertEqual(finance.post(review, decision, format='json').status_code, 409)
        self.assertIsNone(read(resolve_store(), order_id=order.pk)['adjustments'][0]['collected'])

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ALLOWED_HOSTS=['*'])
    def test_addon_uses_two_precise_compensation_lots_without_store_funding(self):
        from console.roi_period import _verified_addon_costs
        from datetime import timedelta
        from orders.models import GameCategory, OrderAddonPayment, ServiceAddonConfiguration, ServiceAddonPriceOption
        from orders.tests.factories import make_service

        _, provider, _, _, _, submit, body, first = self._prepare_settled_income_adjustment(compensation=True, award=105)
        second = self.ok(self.client.post(submit, {**body, 'amount': 195, 'offline_reference': 'paired-second',
            'client_request_id': 'second-award'}, format='json'))
        slug, finance, _ = self._aftersale_finance_client()
        for item in (first, second):
            self.ok(finance.post(f'/api/admin/platform/aftersale-compensations/{slug}/{item["id"]}/review',
                {'decision': 'APPROVE', 'reason': '两笔赔付', 'client_request_id': f'approve-{item["id"]}'}, format='json'))
        self.enterContext(override_settings(BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True))
        self.service.fulfillment_provider_count = self.service.billing_provider_count = 1
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
        payload = {'service_id': self.service.pk, 'provider_id': provider.account_id, 'support_contact_id': self.card.pk,
                   'coin_units_per_coin': 100, 'expected_amount': 1500}
        game = GameCategory.objects.create(name='赔付加购')
        self.service.game_category = game
        self.service.save(update_fields=['game_category'])
        self.provider.escort_profile.service_items.add(self.service)
        addon = make_service(is_addon=True, game_category=game)
        option = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon, enabled=True,
            condition_mode='NONE', conditions='', version=1)
        ServiceAddonPriceOption.objects.create(configuration=option, unit='HOUR', price=100)
        self.login(self.boss)
        order = self.ok(self.client.post('/api/orders/create/', {**payload, 'compensation_balance_amount': 0,
            'client_request_id': 'main-before-compensation-addon'}, format='json'))
        path = f'/api/orders/orders/{order["id"]}/'
        self.login(self.provider)
        self.ok(self.client.post(path + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.boss)
        intent = self.ok(self.client.post(path + 'addons/intents/', {'addon_id': addon.pk,
            'provider_account_id': provider.account_id, 'unit': 'HOUR', 'quantity': 1, 'configuration_version': 1,
            'expected_amount': 1000, 'coin_units_per_coin': 100, 'gift_balance_amount': 0,
            'compensation_balance_amount': 300, 'request_id': 'paired-addon'}, format='json'))
        result = self.ok(self.client.post(path + f'addons/intents/{intent["id"]}/pay/', {}, format='json'))
        payment = OrderAddonPayment.objects.get(pk=result['payment_id'])
        self.assertEqual(list(payment.allocations.filter(kind='COMPENSATION').order_by('pk')
                              .values_list('amount', 'lot__remaining')), [(105, 0), (195, 0)])
        self.assertEqual((payment.principal, payment.collected_units, payment.provider_income, payment.store_income,
                          payment.funding_required), (70, 30, 81, 19, 0))
        costs = _verified_addon_costs([payment], payment.paid_at, payment.paid_at + timedelta(seconds=1))
        self.assertEqual(costs, {'provider': 81, 'gift_compensation': 0})

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ALLOWED_HOSTS=['*'])
    def test_aftersale_settled_income_adjustment_posts_only_after_scoped_finance_review(self):
        order, wallet, original, before_count, case_path, submit, body, pending = (
            self._prepare_settled_income_adjustment()
        )
        slug, finance_client, grant = self._aftersale_finance_client(scope_slug='xinan')
        queue = f'/api/admin/platform/aftersale-adjustments/{slug}'
        review = f'{queue}/{pending["id"]}/review'
        decision = {'decision': 'APPROVE', 'reason': '财务核对原凭证一致', 'client_request_id': 'offline-adjustment-review'}
        self.assertEqual(finance_client.post(review, decision, format='json').status_code, 404)
        grant.scope_slug = slug
        grant.save(update_fields=['scope_slug'])
        self.assertEqual(self.ok(finance_client.get(queue))['results'], [pending])
        wallet_path = f'/api/admin/wallets/{wallet.pk}/adjust/'
        correction = {'coin_units_per_coin': 100, 'reason': '核对独立调整', 'remark': '隔离验证余额不足'}
        self.ok(self.client.post(wallet_path, {**correction, 'amount': -1300,
            'client_request_id': 'before-adjustment-approval-balance'}, format='json'))
        refused = finance_client.post(review, decision, format='json')
        self.assertEqual((refused.status_code, refused.data.get('errorCode')), (409, 'AFTERSALE_ADJUSTMENT_APPROVAL_REFUSED'))
        self.assertEqual(self.ok(finance_client.get(queue))['results'], [pending])
        self.ok(self.client.post(wallet_path, {**correction, 'amount': 1300,
            'client_request_id': 'after-adjustment-approval-refusal'}, format='json'))
        posted = self.ok(finance_client.post(review, decision, format='json'))
        self.assertEqual(posted['status'], 'APPROVED')
        self.assertEqual(self.ok(finance_client.post(review, decision, format='json')), posted)
        another = finance_client.post(review, {**decision, 'client_request_id': 'offline-adjustment-other-review'}, format='json')
        self.assertEqual((another.status_code, another.data.get('errorCode')), (409, 'AFTERSALE_ADJUSTMENT_ALREADY_REVIEWED'))
        self.assertEqual(finance_client.post(review, {**decision, 'decision': 'REJECT'}, format='json').status_code, 409)
        wallet.refresh_from_db()
        adjustment = wallet.transactions.get(pk=posted['adjustment_transaction_id'], tx_type='ADJUST')
        self.assertEqual((wallet.balance, wallet.frozen_amount, adjustment.amount, adjustment.coin_units_per_coin),
                         (1190, 0, -205, 100))
        choices = self.ok(self.client.get(case_path + '/income-adjustment-sources/'))
        self.assertEqual([(row['income_transaction_id'], row['recoverable_amount']) for row in choices],
                         [(original.pk, 1190)])
        self.assertIsNone(adjustment.order_id)
        from orders.tests.test_order_reconciliation import read
        from stores.context import resolve_store
        evidence, = read(resolve_store(), order_id=order.pk)['adjustments']
        self.assertEqual((evidence['income'], evidence['debit'], evidence['collected']),
                         (original.pk, adjustment.pk, 205))
        self.assertEqual((order.transactions.count(), order.refund_records.count()), (before_count, 0))
        self.assertEqual(self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['settlement_status'], 'SETTLED')
        over = self.client.post(submit, {**body, 'client_request_id': 'offline-adjustment-over',
            'offline_reference': 'OFFLINE-CASE-OVER', 'amount': 1191}, format='json')
        self.assertEqual(over.status_code, 409)
        followup = self.ok(self.client.post(submit, {**body, 'client_request_id': 'offline-adjustment-reject-request',
            'offline_reference': 'OFFLINE-CASE-REJECT'}, format='json'))
        rejected = self.ok(finance_client.post(f'{queue}/{followup["id"]}/review', {
            **decision, 'decision': 'REJECT', 'client_request_id': 'offline-adjustment-reject',
        }, format='json'))
        self.assertEqual((rejected['status'], rejected['adjustment_transaction_id']), ('REJECTED', None))
        wallet.refresh_from_db()
        self.assertEqual((wallet.balance, wallet.transactions.filter(tx_type='ADJUST', remark__startswith='售后收益调账').count()),
                         (1190, 1))

    def test_aftersale_adjustment_distinguishes_equal_referral_and_service_credits(self):
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        provider, buyer = self.accounts[self.provider.pk], self.accounts[self.boss.pk]
        buyer.inviter, buyer.inviter_commission_rate = provider, 100
        buyer.save(update_fields=['inviter', 'inviter_commission_rate'])
        self.service.commission_rate = 50
        self.service.save(update_fields=['commission_rate'])
        order = self.new_order()
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'aftersale:income_adjustment']
        role.save(update_fields=['permissions'])
        self.login(self.provider)
        order_path = f'/api/orders/orders/{order.pk}'
        self.ok(self.client.post(order_path + '/start/', {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [provider.pk],
            'reason': '原服务线下核对', 'client_request_id': 'same-credit-original-case',
        }, format='json'))
        case_path = f'/api/admin/aftersales/{case["id"]}'
        self.ok(self.client.post(case_path + '/resolve/', {'resolution': '记录原案，服务继续'}, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(order_path + '/complete/', {'completion_image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        service = order.transactions.get(tx_type='INCOME', remark=f'订单收入：{order.order_no}')
        referral = order.transactions.get(tx_type='INCOME', remark=f'推荐分佣：{order.order_no}')
        self.assertEqual((service.wallet_id, service.amount), (referral.wallet_id, referral.amount))
        path = case_path + '/income-adjustments/'
        body = {'provider_account_id': provider.pk, 'amount': 100, 'coin_units_per_coin': 100,
                'offline_reference': 'OFFLINE-SAME-CREDIT', 'reason': '线下核对原服务收益',
                'client_request_id': 'same-credit-adjustment'}
        self.assertEqual(self.client.post(path, {**body, 'income_transaction_id': referral.pk}, format='json').status_code, 409)
        pending = self.ok(self.client.post(path, {**body, 'income_transaction_id': service.pk}, format='json'))
        self.assertEqual((pending['status'], pending['income_transaction_id']), ('PENDING', service.pk))

    @skipUnlessDBFeature('has_select_for_update')
    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_aftersale_adjustment_distinguishes_equal_addon_and_service_credits(self):
        order, payment, _, _, _, _, _ = self._buy_precise_addon(addon_price=150)
        provider = self.accounts[self.provider.pk]
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'aftersale:income_adjustment']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        addon_case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'addon_payment_id': payment.pk,
            'affected_provider_account_ids': [provider.pk], 'affected_segment_ids': [payment.intent.segment_id],
            'reason': '加购原工单线下核对', 'client_request_id': 'same-addon-only-case',
        }, format='json'))
        self.ok(self.client.post(f'/api/admin/aftersales/{addon_case["id"]}/resolve/', {
            'resolution': '记录原案，加购继续服务',
        }, format='json'))
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [provider.pk], 'reason': '原服务线下核对',
            'client_request_id': 'same-addon-original-case',
        }, format='json'))
        case_path = f'/api/admin/aftersales/{case["id"]}'
        self.ok(self.client.post(case_path + '/resolve/', {'resolution': '记录原案，服务继续'}, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        service = order.precise_settlement.shares.get().income_transaction
        addon = payment.settlements.get().income_transaction
        self.assertEqual((service.wallet_id, service.amount), (addon.wallet_id, addon.amount))
        Transaction.objects.filter(pk=addon.pk).update(remark=service.remark)
        path = case_path + '/income-adjustments/'
        body = {'provider_account_id': provider.pk, 'amount': 100, 'coin_units_per_coin': 100,
                'offline_reference': 'OFFLINE-SAME-ADDON', 'reason': '线下核对原服务收益',
                'client_request_id': 'same-addon-adjustment'}
        old_scope = {'case_request_id': 'same-addon-only-case'}
        self.assertEqual(self.ok(self.client.get(case_path + '/income-adjustment-sources/', old_scope)), [])
        wrong_round = self.client.post(path, {**body, **old_scope, 'income_transaction_id': service.pk}, format='json')
        self.assertEqual(wrong_round.status_code, 409, wrong_round.data)
        wrong = self.client.post(path, {**body, 'income_transaction_id': addon.pk}, format='json')
        self.assertEqual(wrong.status_code, 409, wrong.data)
        pending = self.ok(self.client.post(path, {**body, 'income_transaction_id': service.pk}, format='json'))
        self.assertEqual((pending['status'], pending['income_transaction_id']), ('PENDING', service.pk))

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_precise_selected_team_one_refund_charges_both_original_seats(self):
        self.exercise_team_split()

    def test_native_config_preview(self):
        url = '/api/admin/config/payment-rules'
        self.login(self.provider)
        for method in (self.client.get, self.client.post, self.client.put):
            self.assertEqual(method(url).status_code, 403)
        self.login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.publish_refund_policy(1000)
        data = dict(refund_compensation_bps=1000, referral_bps=0, fee_phase='AFTER', referral_rounding='HALF_UP',
                    paid=3000, refund=3000, seats=[dict(original=1000, kind='FIXED', cut=53, liable=True),
                                                   dict(original=2000, kind='PERCENT', cut=20, liable=True)])
        rows = self.ok(self.client.post(url, data, format='json'))['seats']
        self.assertEqual([r['provider_due'] for r in rows], [1000, 1800])
        data['seats'][0]['liable'] = False
        self.assertEqual(self.client.post(url, data, format='json').status_code, 400)
        self.assertEqual(self.ok(self.client.get(url))['fee_phase'], 'BEFORE')

    def publish_refund_policy(self, rate):
        from uuid import uuid4
        self.login(self.admin)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'order:payment_rules']
        role.save(update_fields=['permissions'])
        url = '/api/admin/config/payment-rules'
        state = self.ok(self.client.get(url))
        self.assertTrue(state['can_publish'])
        payload = dict(request_id=str(uuid4()), expected_revision=state['revision'], refund_compensation_bps=rate,
                       referral_bps=0, fee_phase='BEFORE', referral_rounding='FLOOR')
        row = self.ok(self.client.put(url, payload, format='json'))
        self.assertEqual(self.ok(self.client.put(url, payload, format='json')), row)
        self.assertEqual(self.client.put(url, {**payload, 'request_id': str(uuid4())}, format='json').status_code, 409)
        self.assertEqual(self.ok(self.client.get(url))['refund_compensation_bps'], rate)
        return row

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_native_team_linear_rule(self):
        self.publish_refund_policy(300)
        self.exercise_team_split(linear=True)

    def exercise_team_split(self, linear=False):
        charge, retained = (240, 1155) if linear else (300, 1095)
        from rest_framework.exceptions import ValidationError
        from console.deposit_clearance import _verified_ordinary_negotiated_person
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import ordinary_negotiation_cost
        from engagement.models import DefaultPaymentSource
        from orders.grab_refunded_facts import negotiated_provider_burdens, verified_coin_refund
        from stores.db import transaction
        from wallet.book_write_gate import WalletBookWritePaused
        from wallet.settlement_clocks import CONFIG_KEY

        self.authorize_platform_service_fee_store()
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        order, second, shop = self._selected_two_person_order(complete=False, first_recharge=250)
        people = sorted(self.accounts[provider.pk].pk for provider in (self.provider, second))
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': people,
            'reason': '两席均停止服务', 'client_request_id': 'both-seats-refund-case',
        }, format='json'))
        case_path = f'/api/admin/aftersales/{case["id"]}'
        query = {'refund_units': 500, 'coin_units_per_coin': 100}
        preview = self.ok(self.client.get(f'{case_path}/negotiation-preview/', query))
        self.assertEqual(preview['rounding_to_store_units'], 0 if linear else 100)
        self.assertEqual(preview['provider_terms'], [
            {'account_id': person, 'original_income_units': 1395, 'retained_units': retained,
             'burden_units': charge, 'additional_units': 0} for person in people
        ])
        proposal = self.ok(self.client.post(f'{case_path}/negotiation-proposal/', {
            **query, 'request_id': 'both-seats-refund-proposal', 'expected_version': 0,
            'explanation': '按两席原价份额分摊',
            'provider_terms': [{'account_id': person, 'retained_units': retained} for person in people],
        }, format='json'))
        reply_path = f'/api/orders/orders/{order.pk}/negotiation-proposal/'
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(reply_path, {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        execute = f'{case_path}/negotiation-execution/'
        payload = {'proposal_id': proposal['id'], 'client_request_id': 'both-seats-refund-execute'}
        self.assertEqual(self.client.post(execute, payload, format='json').status_code, 400)
        self.assertFalse(order.refund_records.exists())
        self.login(second)
        self.ok(self.client.post(reply_path, {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        receipt = self.ok(self.client.post(execute, payload, format='json'))
        self.assertEqual(self.ok(self.client.post(execute, payload, format='json')), receipt)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PARTIALLY_REFUNDED'))
        self.assertFalse(order.providers.filter(released_at__isnull=True).exists())
        self.assertEqual(list(order.transactions.filter(tx_type='REFUND').values_list('amount', flat=True)), [500])
        self.assertEqual(list(DefaultPaymentSource.objects.filter(snapshot__order=order).order_by('allocation_id')
                              .values_list('refunded_amount', flat=True)), [250, 250])
        for user in (self.provider, second):
            report = ProviderReport.objects.get(order=order, provider=user)
            self.login(user)
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                     {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
            self._approve_precise_report(order, user)
            confirm_due_consumption()
            if user == self.provider:
                self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
                self.assertFalse(order.platform_service_fees.exists())
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                         {person: retained for person in people})
        self.assertEqual(list(order.transactions.filter(tx_type='SHOP_INCOME').order_by('pk')
                              .values_list('amount', 'coin_units_per_coin')), [(190, 100)] if linear else [(210, 100), (100, 100)])
        shop.refresh_from_db()
        self.assertEqual(shop.balance, 190 if linear else 310)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.net_original_coin_hundredths, fee.fee_coin_hundredths), (2500, 25))
        self.assertEqual(self.ok(self.client.get(execute, payload)), receipt)
        with (override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
              patch('orders.referral_refund_lifecycle.admit_wallet_write', side_effect=WalletBookWritePaused) as admit):
            self.assertEqual(self.ok(self.client.post(execute, payload, format='json')), receipt)
            admit.assert_not_called()
        order.refresh_from_db()
        refund = order.refund_records.get()
        if linear:
            self.assertEqual(verify_refund_wallet_event(refund).amount, 500)
            self.assertEqual(list(refund.negotiation_execution.shares.values_list('burden', flat=True)), [240, 240])
            return
        now = timezone.now()
        fact = verified_coin_refund(order, as_of=now)
        self.assertEqual(fact.refunded_units, 50)
        self.assertEqual(negotiated_provider_burdens(order, fact.refund_ids, people, as_of=now)[0],
                         {person: 30 for person in people})
        self.assertEqual(verify_refund_wallet_event(refund).amount, 500)
        for assignment in order.providers.all():
            handled, person = _verified_ordinary_negotiated_person(order, assignment)
            self.assertTrue(handled)
            self.assertEqual(person.retained_income, 1095)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual((detail['precise_income']['provider_income'], detail['precise_income']['shop_income']), (2190, 310))
        self.assertEqual(ordinary_negotiation_cost(order, order.created_at - timedelta(minutes=1),
                                                  timezone.now() + timedelta(minutes=1)),
                         {'provider': 2190, 'referral': 0, 'gift_compensation': 0, 'coin_units_per_coin': 100})
        for user in (self.provider, second):
            self.login(user)
            person = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['precise_income']
            self.assertEqual((person['expected_income'], person['posted_income']), (1095, 1095))
        self.login(self.admin)
        with transaction.atomic():
            order.transactions.filter(tx_type='SHOP_INCOME', amount=100).update(coin_units_per_coin=10)
            self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            self.assertIsNone(negotiated_provider_burdens(order, fact.refund_ids, people, as_of=now))
            self.assertEqual(_verified_ordinary_negotiated_person(order, order.providers.first()), (True, None))
            with self.assertRaises(ValidationError):
                verify_refund_wallet_event(refund)
            transaction.set_rollback(True)
        with transaction.atomic():
            saved_proposal = refund.negotiation_execution.proposal
            saved_proposal.decisions.filter(role='BOSS').update(decided_at=saved_proposal.created_at - timedelta(seconds=1))
            with self.assertRaises(ValidationError):
                verify_refund_wallet_event(refund)
            transaction.set_rollback(True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_precise_team_can_refund_the_unpaid_seat_after_the_other_seat_is_paid(self):
        self.exercise_precise_team_prior_paid_refund()

    def exercise_precise_team_prior_paid_refund(self):
        from engagement.models import DefaultPaymentSource
        from orders.platform_service_fee_period import fee_period
        from stores.db import transaction
        from wallet.settlement_clocks import CONFIG_KEY

        self.authorize_platform_service_fee_store()
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        order, second, shop = self._selected_two_person_order(complete=False)
        first_account, second_account = (self.accounts[provider.pk].pk for provider in (self.provider, second))
        order_path = f'/api/orders/orders/{order.pk}/'
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'support:edit']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [second_account],
            'reason': '履约中核对第二席', 'client_request_id': 'unpaid-seat-original-case',
        }, format='json'))
        for provider in (self.provider, second):
            self.login(provider)
            self.ok(self.client.post(order_path + 'complete/', {'completion_image': flow.screenshot()}, format='multipart'))
        order.refresh_from_db()
        completed_at = order.completed_at
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        first = order.transactions.get(tx_type='INCOME')
        self.assertEqual((first.wallet.account_id, first.amount, first.coin_units_per_coin), (first_account, 1395, 100))
        first_share = order.precise_settlement.shares.get(provider_account_id=first_account)
        second_share = order.precise_settlement.shares.get(provider_account_id=second_account)
        first_clock = SettlementClockEvidence.objects.get(order=order, subject_type='PRECISE_SHARE',
                                                           subject_id=first_share.pk, operation='PERSON')
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        self.assertFalse(order.platform_service_fees.exists())
        admin_path = f'/api/admin/aftersales/{case["id"]}/'
        amount = {'refund_units': 300, 'coin_units_per_coin': 100}
        preview = self.ok(self.client.get(admin_path + 'negotiation-preview/', amount))
        self.assertEqual(preview['provider_terms'], [{'account_id': second_account, 'original_income_units': 1395,
            'retained_units': 1095, 'burden_units': 300, 'additional_units': 0}])
        proposal = self.ok(self.client.post(admin_path + 'negotiation-proposal/', {**amount,
            'request_id': 'unpaid-seat-refund-proposal', 'expected_version': 0, 'explanation': '只退第二席',
            'provider_terms': [{'account_id': second_account, 'retained_units': 1095}],
        }, format='json'))
        for provider in (self.boss, second):
            self.login(provider)
            self.ok(self.client.post(order_path + 'negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        execute = admin_path + 'negotiation-execution/'
        body = {'proposal_id': proposal['id'], 'client_request_id': 'unpaid-seat-refund-execute'}
        for rows, fields in ((Transaction.objects.filter(pk=first.pk), {'coin_units_per_coin': 10}),
                             (SettlementClockEvidence.objects.filter(pk=first_clock.pk),
                              {'observed_at': first_clock.observed_at + timedelta(seconds=1)})):
            with transaction.atomic():
                rows.update(**fields)
                rejected = self.client.post(execute, body, format='json')
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.assertFalse(order.refund_records.exists())
                self.assertFalse(DefaultPaymentSource.objects.filter(snapshot__order=order, refunded_amount__gt=0).exists())
                transaction.set_rollback(True)
        with transaction.atomic():
            SettlementClockEvidence.objects.create(order=order, subject_type='PRECISE_SHARE',
                subject_id=second_share.pk, operation='PERSON', observed_at=first_clock.observed_at,
                deadline_at=first_clock.deadline_at, clock_evidence=first_clock.clock_evidence)
            rejected = self.client.post(execute, body, format='json')
            self.assertEqual(rejected.status_code, 400, rejected.data)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(DefaultPaymentSource.objects.filter(snapshot__order=order, refunded_amount__gt=0).exists())
            transaction.set_rollback(True)
        receipt = self.ok(self.client.post(execute, body, format='json'))
        refund = order.refund_records.get()
        self.assertEqual((refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin,
                          refund.recovered_amount), (300, 100, 0))
        self.assertEqual(list(DefaultPaymentSource.objects.filter(snapshot__order=order)
                             .values_list('amount', 'refunded_amount')), [(3000, 300)])
        self.assertEqual(self.ok(self.client.get(execute, body)), receipt)
        with transaction.atomic():
            type(refund).objects.filter(pk=refund.pk).update(benefit_effects=[])
            self.assertEqual(self.client.get(execute, body).status_code, 400)
            transaction.set_rollback(True)
        order.refresh_from_db()
        self.assertEqual((order.completed_at, order.payment_status), (completed_at, 'PARTIALLY_REFUNDED'))
        self._approve_precise_report(order, second)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                         {first_account: 1395, second_account: 1095})
        self.assertEqual(order.transactions.get(tx_type='INCOME', wallet__account_id=first_account).pk, first.pk)
        first_share.refresh_from_db()
        self.assertEqual((first_share.posted_at, first_share.income_transaction_id), (first_clock.observed_at, first.pk))
        self.assertEqual(Wallet.objects.get(account_id=first_account).balance, 1395)
        shop.refresh_from_db()
        self.assertEqual(shop.balance, 210)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.net_original_coin_hundredths, fee.fee_coin_hundredths), (2700, 27))
        self.assertEqual(fee_period(timezone.localdate(fee.settled_at).replace(day=1))['net_coin_hundredths'], 27)
        self.assertEqual(self.ok(self.client.post(execute, body, format='json')), receipt)
        with transaction.atomic():
            Transaction.objects.filter(pk=first.pk).update(coin_units_per_coin=10)
            self.assertEqual(self.client.get(execute, body).status_code, 400)
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            transaction.set_rollback(True)
        return order, execute, body, receipt

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_precise_two_person_first_refund_only_affects_original_selected_seat(self):
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, second, shop, case_id, payload, receipt = self._start_precise_team_refund()
        first_account, second_account = (self.accounts[provider.pk].pk for provider in (self.provider, second))
        execute = f'/api/admin/aftersales/{case_id}/negotiation-execution/'

        self.login(second)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/',
                                 {'completion_image': flow.screenshot()}, format='multipart'))
        first_report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{first_report.pk}/images/',
                                 {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(list(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                         [(first_account, 1195)])
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        self.assertFalse(order.platform_service_fees.exists())
        halfway = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual((halfway['settlement_status'], halfway['precise_income']['provider_income']), ('WAITING', 2590))
        self.assertEqual(self.ok(self.client.get(execute, payload)), receipt)
        self.login(second)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((detail['precise_income']['expected_income'], detail['precise_income']['posted_income']),
                         (1395, None))
        self._approve_precise_report(order, second)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                         {first_account: 1195, second_account: 1395})
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, 210)
        shop.refresh_from_db()
        self.assertEqual(shop.balance, 210)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.net_original_coin_hundredths, fee.fee_coin_hundredths), (2800, 28))
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], 28)
        self.assertEqual(self.ok(self.client.get(execute, payload)), receipt)
        with transaction.atomic():
            order.transactions.filter(tx_type='INCOME', wallet__account_id=second_account).update(coin_units_per_coin=10)
            self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
            self.assertEqual(detail['settlement_status'], 'REVIEW')
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            transaction.set_rollback(True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       NEGOTIATION_FOLLOWUP_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_precise_team_second_round_preserves_first_actual_refund_and_income(self):
        self.exercise_team_followup()

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       NEGOTIATION_FOLLOWUP_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_native_team_followup_rule(self):
        self.publish_refund_policy(300)
        self.exercise_team_followup(linear=True)

    def exercise_team_followup(self, linear=False):
        first, second_income, shop_income = (1203, 1107, 190) if linear else (1195, 1095, 210)
        from engagement.models import DefaultPaymentSource
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, second, shop, case_id, first_payload, first_receipt = self._start_precise_team_refund(first_recharge=250, charge=1395 - first)
        first_account, second_account = (self.accounts[provider.pk].pk for provider in (self.provider, second))
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [second_account],
            'reason': '第二席停止服务', 'client_request_id': 'second-seat-refund-case',
        }, format='json'))
        self.assertEqual(case['id'], case_id)
        admin_path = f'/api/admin/aftersales/{case_id}'
        query = {'refund_units': 300, 'coin_units_per_coin': 100}
        preview = self.ok(self.client.get(f'{admin_path}/negotiation-preview/', query))
        self.assertEqual((preview['coin_units_per_coin'], preview['provider_terms']), (100, [{
            'account_id': second_account, 'original_income_units': 1395, 'retained_units': second_income,
            'burden_units': 1395 - second_income, 'additional_units': 0,
        }]))
        proposal = self.ok(self.client.post(f'{admin_path}/negotiation-proposal/', {
            'request_id': 'second-seat-refund-proposal', 'expected_version': 1,
            'explanation': '第二席退回三个店币', 'provider_terms': [{'account_id': second_account, 'retained_units': second_income}],
            **query,
        }, format='json'))
        user_path = f'/api/orders/orders/{order.pk}/negotiation-proposal/'
        for user in (self.boss, second):
            self.login(user)
            self.ok(self.client.post(user_path, {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        execute = f'{admin_path}/negotiation-execution/'
        payload = {'proposal_id': proposal['id'], 'client_request_id': 'second-seat-refund-execute'}
        second_receipt = self.ok(self.client.post(execute, payload, format='json'))
        self.assertEqual(self.ok(self.client.get(execute, first_payload)), first_receipt)
        self.assertEqual(self.ok(self.client.post(execute, first_payload, format='json')), first_receipt)
        self.assertEqual(self.ok(self.client.post(execute, payload, format='json')), second_receipt)
        wrong = self.client.get(execute, {**first_payload, 'client_request_id': payload['client_request_id']})
        self.assertNotEqual(wrong.status_code, 200)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PARTIALLY_REFUNDED'))
        sources = DefaultPaymentSource.objects.filter(snapshot__order=order).order_by('allocation_id')
        self.assertEqual(list(sources.values_list('amount', 'refunded_amount')), [(250, 250), (2750, 250)])
        self.assertEqual(list(order.transactions.filter(tx_type='REFUND').order_by('pk').values_list('amount', 'coin_units_per_coin')),
                         [(200, 100), (300, 100)])
        for provider in (self.provider, second):
            report = ProviderReport.objects.get(order=order, provider=provider)
            self.login(provider)
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                     {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
            self._approve_precise_report(order, provider)
            if provider == self.provider:
                confirm_due_consumption()
                self.assertEqual(list(order.transactions.filter(tx_type='INCOME').values_list('amount', flat=True)), [first])
                self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
                self.assertFalse(order.platform_service_fees.exists())
                interim = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
                self.assertEqual((interim['settlement_status'], interim['precise_income']['provider_income']), ('WAITING', first + second_income))
                self.assertEqual(self.ok(self.client.get(execute, first_payload)), first_receipt)
                self.assertEqual(self.ok(self.client.get(execute, payload)), second_receipt)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                         {first_account: first, second_account: second_income})
        shop.refresh_from_db()
        self.assertEqual(shop.balance, shop_income)
        self.assertEqual(self.ok(self.client.get(execute, first_payload)), first_receipt)
        self.assertEqual(self.ok(self.client.get(execute, payload)), second_receipt)
        self.assertEqual(order.transactions.count(), 6)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual((detail['settlement_status'], detail['precise_income']['shop_income']), ('SETTLED', shop_income))
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.payment_id, fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths, fee.status), (order.precise_settlement.payment_id, 3000, 2500, 25, 'ACCRUED'))
        self.assertFalse(fee.reversals.exists())
        fee_detail = self._platform_service_fee_detail(order)
        self.assertEqual((fee_detail['fee_coin_hundredths'], fee_detail['fee_coins']), (25, 0))
        month = {'month': timezone.localtime(fee.settled_at).strftime('%Y-%m')}
        period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
        self.assertEqual((period['status'], period['accrued_coin_hundredths']), ('VERIFIED', 25))
        from wallet.book_write_gate import WalletBookWritePaused
        with (override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
              patch('orders.referral_refund_lifecycle.admit_wallet_write', side_effect=WalletBookWritePaused) as admit):
            self.assertEqual(self.ok(self.client.post(execute, first_payload, format='json')), first_receipt)
            self.assertEqual(self.ok(self.client.post(execute, payload, format='json')), second_receipt)
            admit.assert_not_called()
        with override_settings(NEGOTIATION_FOLLOWUP_ENABLED=False, NEGOTIATION_REFUND_EXECUTION_ENABLED=False):
            self.assertEqual(self.ok(self.client.get(execute, first_payload)), first_receipt)
            self.assertEqual(self.ok(self.client.get(execute, payload)), second_receipt)
        with transaction.atomic():
            order.transactions.filter(tx_type='REFUND', amount=200).update(coin_units_per_coin=10)
            self.assertNotEqual(self.client.get(execute, first_payload).status_code, 200)
            self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
            self.assertEqual(self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['settlement_status'], 'REVIEW')
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
            self.assertEqual((period['status'], period['accrued_coin_hundredths']), ('REVIEW', None))
            self.assertEqual(order.transactions.count(), 6)
            transaction.set_rollback(True)

    def _approve_precise_report(self, order, provider):
        report = ProviderReport.objects.get(order=order, provider=provider)
        self.login(provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        return report

    def test_precise_two_person_settlement_pays_original_seats_and_store_once(self):
        from orders.models import OrderProvider
        from orders.precise_settlement_models import OrderPreciseSettlementShare
        from orders.refunds import RefundError, build_refund_plan

        order, second, shop = self._selected_two_person_order()
        reports = [self._approve_precise_report(order, provider) for provider in (self.provider, second)]

        self.make_historical(order, reports[0])
        confirm_due_consumption()
        first = order.transactions.get(tx_type='INCOME')
        self.assertEqual((first.amount, first.coin_units_per_coin, first.wallet.account_id),
                         (1395, 100, self.accounts[self.provider.pk].pk))
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        self.login(self.provider)
        report_data = next(row for row in self.ok(self.client.get('/api/wallet/reports/')) if row['id'] == reports[0].pk)
        self.assertEqual(report_data['settlement_status'], 'SETTLED')
        self.assertEqual(report_data['precise_income']['posted_income'], 1395)
        self.assertEqual(report_data['precise_income']['coin_units_per_coin'], 100)
        provider_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual(provider_order['precise_income']['posted_income'], 1395)
        self.assertTrue(provider_order['my_assignment_settled'])
        breakdown = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual((breakdown['coin_units_per_coin'], breakdown['totals']['posted_income_raw']), (100, 1395))
        self.login(second)
        provider_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertIsNone(provider_order['precise_income']['posted_income'])
        self.assertFalse(provider_order['my_assignment_settled'])
        with self.assertRaisesMessage(RefundError, '已入账的百分位收益须按原分账凭证核对退款'):
            build_refund_plan(order)

        first_share = OrderPreciseSettlementShare.objects.get(income_transaction=first)
        tampered_time = first_share.posted_at - timedelta(microseconds=1)
        OrderProvider.objects.filter(pk=first_share.assignment_id).update(settled_at=tampered_time)
        OrderPreciseSettlementShare.objects.filter(pk=first_share.pk).update(posted_at=tampered_time)
        self.login(self.provider)
        provider_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertIsNone(provider_order['precise_income']['posted_income'])
        OrderProvider.objects.filter(pk=first_share.assignment_id).update(settled_at=first_share.posted_at)
        OrderPreciseSettlementShare.objects.filter(pk=first_share.pk).update(posted_at=first_share.posted_at)

        self.make_historical(order, reports[1])
        Transaction.objects.filter(pk=first.pk).update(coin_units_per_coin=10)
        confirm_due_consumption()
        self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 1)
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        self.login(self.provider)
        provider_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertIsNone(provider_order['precise_income']['expected_income'])
        self.assertIsNone(provider_order['my_assignment_settled'])
        Transaction.objects.filter(pk=first.pk).update(coin_units_per_coin=100)
        Wallet.objects.filter(pk=first.wallet_id).update(is_active=False)
        confirm_due_consumption()
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -3000, 100), ('INCOME', 1395, 100), ('INCOME', 1395, 100), ('SHOP_INCOME', 210, 100)])
        self.assertEqual(SettlementClockEvidence.objects.filter(order=order, subject_type='PRECISE_SHARE').count(), 2)
        self.assertEqual(SettlementClockEvidence.objects.get(order=order, subject_type='PRECISE_ORDER').observed_at, order.settled_at)
        self.assertEqual(list(Wallet.objects.filter(user__in=(self.provider, second)).values_list('balance', flat=True)), [1395, 1395])
        shop.refresh_from_db()
        self.assertEqual(shop.balance, 210)
        self.login(self.boss)
        boss_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual(boss_order['settlement_status'], 'SETTLED')
        self.assertIsNone(boss_order['precise_income'])
        self.login(self.admin)
        admin_order = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual(admin_order['precise_income'], {'coin_units_per_coin': 100, 'provider_income': 2790, 'shop_income': 210})
        breakdown = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual([(row['coin_units_per_coin'], row['totals']['posted_income_raw'])
                          for row in breakdown['providers']], [(100, 1395), (100, 1395)])

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_two_person_settlement_obeys_actual_database_clock(self):
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        order, second, shop = self._selected_two_person_order()
        self.assertEqual((order.service_aftersale_hours, order.service_freeze_hours, order.service_clock_version), (0, 0, 1))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(list(order.transactions.exclude(tx_type='PAY').values_list('tx_type', 'amount')),
                         [('INCOME', 1395)])
        self._approve_precise_report(order, second)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -3000, 100), ('INCOME', 1395, 100), ('INCOME', 1395, 100), ('SHOP_INCOME', 210, 100)])
        shop.refresh_from_db()
        self.assertEqual(shop.balance, 210)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_aftersale_uses_store_clock_after_one_or_both_seats_are_paid(self):
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        order, second, _ = self._selected_two_person_order()
        order.refresh_from_db()
        for index, provider in enumerate((self.provider, second), start=1):
            self._approve_precise_report(order, provider)
            confirm_due_consumption()
            self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), index)
            order.refresh_from_db()
            self.assertEqual(bool(order.settled_at), index == 2)
            self.login(self.boss)
            with patch('orders.refunds.timezone.now', return_value=order.completed_at - timedelta(seconds=1)):
                path = f'/api/orders/orders/{order.pk}/'
                response = self.client.post(path + 'aftersale/', {
                    'reason': '申请核对已入账服务', 'client_request_id': f'lagging-clock-{index}',
                }, format='json')
                self.assertNotEqual(response.data['code'], 0, response.data)
            self.assertFalse(order.aftersales.exists())
        from orders.models import Evaluation
        with patch('orders.refunds.timezone.now', return_value=order.completed_at - timedelta(seconds=1)):
            self.ok(self.client.post('/api/orders/evaluate/', {
                'order_id': order.pk, 'provider_account_id': self.accounts[self.provider.pk].pk,
                'score': 1, 'skill_score': 5, 'attitude_score': 5, 'communication_score': 5,
            }, format='json'))
        evaluation = Evaluation.objects.get(order=order)
        self.assertEqual((evaluation.low_rating_aftersale_state, evaluation.low_rating_aftersale_id), ('EXPIRED', None))
        self.assertFalse(order.aftersales.exists())

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_aftersale_records_store_opening_despite_application_clock_skew(self):
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 1, "income_freeze_hours": 0, "version": 1}',
        })
        order, _, _ = self._selected_two_person_order()
        order.refresh_from_db()
        self.login(self.boss)
        path = f'/api/orders/orders/{order.pk}/aftersale/'
        body = {'reason': '期内确认本次服务', 'client_request_id': 'database-clock-opening'}
        from common.mysql_test_support import mysql_session_time
        with mysql_session_time(order.completed_at + timedelta(minutes=5)), \
                patch('orders.refunds.timezone.now', return_value=order.completed_at - timedelta(seconds=1)):
            opened = self.ok(self.client.post(path, body, format='json'))
            self.assertEqual(self.ok(self.client.post(path, body, format='json')), opened)
        case = order.aftersales.get()
        self.assertGreaterEqual(case.created_at, order.completed_at)
        self.assertLess(case.created_at, order.completed_at + timedelta(hours=1))
        self.assertEqual(case.history[0]['created_at'], case.created_at.isoformat())

    @skipUnlessDBFeature('has_select_for_update')
    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_precise_team_platform_fee_accrues_once_after_both_seats(self):
        from stores.db import transaction
        from wallet.settlement_clocks import CONFIG_KEY

        self.authorize_platform_service_fee_store()
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        order, second, shop = self._selected_two_person_order()
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(list(order.transactions.exclude(tx_type='PAY').values_list('tx_type', 'amount')),
                         [('INCOME', 1395)])
        self.assertFalse(order.platform_service_fees.exists())

        self._approve_precise_report(order, second)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        plan = order.precise_settlement
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.payment_id, fee.settled_at), (plan.payment_id, plan.finalized_at))
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths, fee.status), (3000, 3000, 30, 'ACCRUED'))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -3000, 100), ('INCOME', 1395, 100), ('INCOME', 1395, 100), ('SHOP_INCOME', 210, 100)])
        shop.refresh_from_db()
        self.assertEqual(shop.balance, 210)

        detail = self._platform_service_fee_detail(order)
        self.assertEqual((detail['status'], detail['fee_coin_hundredths'], detail['fee_coins']), ('ACCRUED', 30, 0))
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
        self.assertEqual((period['status'], period['accrued_coin_hundredths']), ('VERIFIED', 30))
        share = plan.shares.get(provider_id=second.pk)
        with transaction.atomic():
            Transaction.objects.filter(pk=share.income_transaction_id).update(coin_units_per_coin=10)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
            period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
            self.assertEqual((period['status'], period['accrued_coin_hundredths']), ('REVIEW', None))
            Order.objects.filter(pk=order.pk).update(required_provider_count=1, escort_mode=Order.EscortMode.SINGLE)
            Transaction.objects.filter(pk=plan.payment_id).update(coin_units_per_coin=10)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_addon_follows_its_own_seat_and_fee_period(self):
        self.exercise_precise_team_addon()

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_addon_partial_refund_reduces_only_its_own_fee(self):
        self.exercise_precise_team_addon(returned=400)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_addon_can_refund_after_only_the_other_seat_is_paid(self):
        self.exercise_precise_team_addon(returned=400, other_already_paid=True)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_with_an_independent_addon_for_each_seat(self):
        self.exercise_precise_team_addon(both_buy=True)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_earlier_fee_survives_later_teammate_refund(self):
        self.exercise_precise_team_addon(both_buy=True, late_returned=400)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_mixed_addon_refunds_only_its_own_seat(self):
        self.exercise_precise_team_addon(both_buy=True, late_returned=400, mixed_teammate=True)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_addon_refund_can_use_another_payment_on_the_same_seat(self):
        self.exercise_precise_team_addon(both_buy=True, late_returned=1100, share_pending=True)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_supporting_addon_can_refund_its_own_remaining_pending_income(self):
        self.exercise_precise_team_addon(both_buy=True, late_returned=1100, share_pending=True, followup_returned=900)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_mixed_addon_can_refund_all_sources_using_same_seat_pending_income(self):
        self.exercise_precise_team_addon(both_buy=True, late_returned=3000, share_pending=True, mixed_teammate=True)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_supporting_addon_can_refund_after_funding_a_mixed_addon_refund(self):
        self.exercise_precise_team_addon(both_buy=True, late_returned=3000, share_pending=True,
                                        mixed_teammate=True, followup_returned=2500)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_mixed_supporting_addon_can_refund_its_remaining_pending_income(self):
        self.exercise_precise_team_addon(both_buy=True, late_returned=3000, share_pending=True,
                                        mixed_teammate=True, mixed_supporting=True,
                                        intermediate_returned=1900, followup_returned=2500)

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_team_uninvolved_addon_can_refund_after_a_same_seat_cross_payment_refund(self):
        self.exercise_precise_team_addon(both_buy=True, late_returned=3000, share_pending=True,
                                        mixed_teammate=True, mixed_supporting=True,
                                        followup_returned=2700, independent_followup=True)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def exercise_precise_team_addon(self, *, returned=0, other_already_paid=False, both_buy=False, late_returned=0,
                                   mixed_teammate=False, share_pending=False, mixed_supporting=False,
                                   intermediate_returned=0, followup_returned=0, independent_followup=False):
        from console.payroll_calculation import month_bounds
        from orders.models import GameCategory, OrderAddonPayment, ServiceAddonConfiguration, ServiceAddonPriceOption
        from orders.platform_service_fee_period import fee_period
        from orders.tests.factories import make_service
        from rest_framework.exceptions import ValidationError
        from stores.db import transaction
        from wallet.settlement_clocks import CONFIG_KEY

        initial_month = timezone.localdate().replace(day=1)
        following_month = (initial_month + timedelta(days=32)).replace(day=1)
        boundary, _ = month_bounds(following_month)
        self.enterContext(self._fee_test_clock(boundary - timedelta(hours=1)))
        self.authorize_platform_service_fee_store()
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        category = GameCategory.objects.create(name='隔离双陪加购')
        self.service.game_category = category
        self.service.save(update_fields=['game_category'])
        addon = make_service(name='隔离指定席位加购', game_category=category, is_addon=True)
        configuration = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon,
            enabled=True, condition_mode='NONE', version=1)
        amount_raw = 3000 if mixed_teammate else 1100
        addon_income = amount_raw * 93 // 100
        addon_shop = amount_raw - addon_income
        ServiceAddonPriceOption.objects.create(configuration=configuration, unit='HOUR', price=amount_raw // 10)
        order, second, shop = self._selected_two_person_order(complete=False, first_recharge=3000)
        provider = self.accounts[second.pk]
        path = f'/api/orders/orders/{order.pk}/'
        if mixed_teammate:
            buyer = Wallet.objects.get(user=self.boss)
            role = self.admin.admin_membership.roles.get()
            role.permissions = [*role.permissions, 'wallet:adjust']
            role.save(update_fields=['permissions'])
            self.login(self.admin)
            for kind in ('GIFT', 'COMPENSATION'):
                self.ok(self.client.post(f'/api/admin/wallets/{buyer.pk}/adjust/', {
                    'amount': 200 if mixed_supporting else 100, 'coin_units_per_coin': 100, 'balance_kind': kind,
                    'remark': '隔离双陪加购资金', 'client_request_id': f'team-addon-{kind.lower()}',
                }, format='json'))

        def complete():
            for person in (self.provider, second):
                self.login(person)
                self.ok(self.client.post(path + 'complete/', {'completion_image': flow.screenshot()}, format='multipart'))

        def buy(account, *, suffix='first'):
            mixed = account.pk != provider.pk and {'first': mixed_teammate, 'second': mixed_supporting}.get(suffix, False)
            gift, compensation = (100, 100) if mixed else (0, 0)
            self.login(self.boss)
            payload = {
                'addon_id': addon.pk, 'provider_account_id': account.pk, 'unit': 'HOUR', 'quantity': 1,
                'configuration_version': 1, 'request_id': f'isolated-team-addon-{account.pk}-{suffix}',
                'expected_amount': amount_raw,
                'coin_units_per_coin': 100, 'gift_balance_amount': gift, 'compensation_balance_amount': compensation,
            }
            if mixed:
                draft = self.ok(self.client.post(path + 'addons/intents/', {
                    **payload, 'request_id': f'isolated-team-addon-short-principal-{suffix}',
                    'gift_balance_amount': gift + 100,
                }, format='json'))
                self.assertFalse(draft['payment_available'], draft)
                before = Wallet.objects.get(pk=buyer.pk).balance
                refused = self.client.post(path + f'addons/intents/{draft["id"]}/pay/', {}, format='json')
                self.assertNotEqual(refused.data['code'], 0)
                self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, before)
                self.assertFalse(OrderAddonPayment.objects.filter(intent_id=draft['id']).exists())
            intent = self.ok(self.client.post(path + 'addons/intents/', payload, format='json'))
            self.assertTrue(intent['payment_available'], intent)
            pay_url = path + f'addons/intents/{intent["id"]}/pay/'
            original = self.ok(self.client.post(pay_url, {}, format='json'))
            self.assertEqual(self.ok(self.client.post(pay_url, {}, format='json')), original)
            payment = OrderAddonPayment.objects.get(pk=original['payment_id'])
            self.assertEqual(payment.buyer_transaction.amount, -amount_raw)
            self.assertEqual(dict(payment.allocations.values_list('kind', 'amount')),
                ({'PREPAID': amount_raw - gift - compensation, 'GIFT': gift, 'COMPENSATION': compensation}
                 if mixed else {'PREPAID': amount_raw}))
            return payment

        paid = buy(provider)
        teammate_payment = buy(self.accounts[self.provider.pk]) if both_buy else None
        supporting_payment = buy(self.accounts[self.provider.pk], suffix='second') if share_pending else None
        independent_payment = buy(self.accounts[self.provider.pk], suffix='third') if independent_followup else None
        seat_payments = [payment for payment in (teammate_payment, supporting_payment, independent_payment) if payment]
        refund_payment = teammate_payment if late_returned else paid
        refund_person = self.provider if late_returned else second
        executions = []

        def open_for(payment, suffix):
            self.login(self.admin)
            payload = {'order_id': order.pk, 'addon_payment_id': payment.pk, 'reason': '部分加购未履约',
                       'affected_provider_account_ids': [payment.intent.provider_id],
                       'affected_segment_ids': [payment.intent.segment_id],
                       'client_request_id': f'isolated-team-addon-case-{suffix}'}
            return payload, self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', payload, format='json'))

        def apply_refund(amount):
            self.login(self.admin)
            proposal_path = f'/api/admin/orders/{order.pk}/addons/payments/{refund_payment.pk}/refund-proposals/'
            prior_returned = refund_payment.funding_amount(sum(refund_payment.refund_records.values_list('amount', flat=True)))
            terms = {'case_id': case['id'], 'case_request_id': opening['client_request_id'], 'create_only': True,
                     'request_id': opening['client_request_id'] + '-plan', 'amount_raw': amount, 'coin_units_per_coin': 100,
                     'explanation': '由该席本笔加购待结承担'}
            if not share_pending or refund_payment == independent_payment:
                refused = self.client.post(proposal_path, {**terms, 'amount_raw': amount_raw}, format='json')
                self.assertNotEqual(refused.data['code'], 0)
            proposal = self.ok(self.client.post(proposal_path, terms, format='json'))
            decision = path + f'addons/payments/{refund_payment.pk}/refund-proposals/{proposal["id"]}/'
            if mixed_teammate:
                self.login(second)
                self.assertNotEqual(self.client.post(decision, {'accepted': True}, format='json').data['code'], 0)
            for person in (self.boss, refund_person):
                self.login(person)
                self.ok(self.client.post(decision, {'accepted': True}, format='json'))
            self.login(self.admin)
            execute = proposal_path + f'{proposal["id"]}/execute/'
            if refund_payment == independent_payment:
                from console.models import AdminAuditLog

                wallet = refund_payment.buyer_transaction.wallet
                wallet.refresh_from_db()
                balance = wallet.balance
                with patch('orders.addon_funding_release.record_addon_funding_release',
                           side_effect=ValidationError('隔离测试：本轮核算失败')):
                    failed = self.client.post(execute, {}, format='json')
                self.assertEqual(failed.status_code, 400, failed.data)
                wallet.refresh_from_db()
                self.assertEqual(wallet.balance, balance)
                self.assertFalse(refund_payment.refund_records.exists())
                self.assertFalse(refund_payment.refund_earning_deductions.exists())
                self.assertFalse(refund_payment.allocations.filter(refunded_amount__gt=0).exists())
                self.assertFalse(AdminAuditLog.objects.filter(path=execute, status_code=200).exists())
                self.assertEqual(teammate_payment.refund_records.count(), 1)
            refund = self.ok(self.client.post(execute, {}, format='json'))['execution_receipt']
            self.assertEqual(refund['wallet_amount'], amount)
            self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], refund)
            executions.append((execute, refund))
            returned_sources = {'PREPAID': amount + prior_returned}
            if mixed_teammate and refund_payment == teammate_payment and amount == amount_raw:
                returned_sources = {'PREPAID': amount - 200, 'GIFT': 100, 'COMPENSATION': 100}
            self.assertEqual(dict(refund_payment.allocations.filter(refunded_amount__gt=0)
                                  .values_list('kind', 'refunded_amount')), returned_sources)
            if share_pending and refund_payment == teammate_payment:
                original_refund = refund_payment.refund_records.get()
                self.assertEqual(dict(original_refund.earning_deductions.values_list('payment_id', 'amount')),
                                 {refund_payment.pk: addon_income, supporting_payment.pk: addon_shop})
                self.assertFalse(supporting_payment.allocations.filter(refunded_amount__gt=0).exists())
                self.assertFalse(paid.refund_earning_deductions.exists())
                self.assertFalse(original_refund.provider_transaction_id or original_refund.deposit_deficits.exists())
            elif refund_payment == independent_payment:
                own_refund = refund_payment.refund_records.get(pk=refund['refund_id'])
                plan = own_refund.proposal.precise_pending_plan
                self.assertEqual((plan['version'], plan['provider_income_before'], plan['main_pending_deduction']),
                                 (1, addon_income, 0))
                self.assertEqual(list(own_refund.earning_deductions.values_list('payment_id', 'amount')),
                                 [(refund_payment.pk, amount // 10)])
                self.assertEqual(supporting_payment.refund_earning_deductions.count(), 1)
                self.assertFalse(supporting_payment.refund_records.exists())
            elif share_pending:
                own_refund = refund_payment.refund_records.get(pk=refund['refund_id'])
                prior_deduction = refund_payment.refund_earning_deductions.get(refund__payment=teammate_payment)
                plan = own_refund.proposal.precise_pending_plan
                self.assertEqual((plan['version'], plan['prior_cross_deduction_id'], plan['provider_income_before']),
                                 (3, prior_deduction.pk, addon_income - addon_shop - prior_returned))
                self.assertEqual(list(own_refund.earning_deductions.values_list('payment_id', 'amount')),
                                 [(supporting_payment.pk, amount)])
            self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '已按原付款退回'}, format='json'))

        if returned or late_returned:
            self.enterContext(self._fee_test_clock(boundary - timedelta(minutes=30)))
            role = self.admin.admin_membership.roles.get()
            role.permissions = [*role.permissions, 'support:edit', 'order:refund']
            role.save(update_fields=['permissions'])
            opening, case = open_for(refund_payment, 'first')
            if followup_returned:
                apply_refund(late_returned)
                self.enterContext(self._fee_test_clock(boundary - timedelta(minutes=25)))
                refund_payment = independent_payment or supporting_payment
                opening, case = open_for(refund_payment, 'followup')
                if intermediate_returned:
                    apply_refund(intermediate_returned)
                    self.enterContext(self._fee_test_clock(boundary - timedelta(minutes=20)))
                    opening, case = open_for(refund_payment, 'final')
            if other_already_paid:
                self.enterContext(self._fee_test_clock(boundary - timedelta(minutes=20)))
                complete()
                self._approve_precise_report(order, self.provider)
                confirm_due_consumption()
                self.assertEqual(Wallet.objects.get(user=self.provider).balance, 1395)
                self.assertFalse(paid.settlements.exists())
            if returned:
                apply_refund(returned)
            if other_already_paid:
                self.enterContext(self._fee_test_clock(boundary + timedelta(minutes=15)))
                self._approve_precise_report(order, second)
                confirm_due_consumption()
                self.assertEqual(confirm_due_consumption(), 0)
                self.assertEqual((Wallet.objects.get(user=self.provider).balance, Wallet.objects.get(user=second).balance),
                                 (1395, 2018))
                self.assertEqual(paid.settlements.count(), 1)
                self.assertEqual(fee_period(following_month)['net_coin_hundredths'], 37)
                return

        self.enterContext(self._fee_test_clock(boundary - timedelta(minutes=15)))
        complete()
        self._approve_precise_report(order, second)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        payout = paid.settlements.get()
        self.assertEqual((payout.amount, payout.income_transaction.wallet.account_id), (addon_income - returned, provider.pk))
        self.assertEqual(payout.shop_income_transaction.amount, addon_shop)
        addon_fee = (amount_raw - returned) // 100
        self.assertEqual(order.platform_service_fees.get().fee_coin_hundredths, addon_fee)
        self.assertEqual((fee_period(initial_month)['status'], fee_period(initial_month)['net_coin_hundredths']),
                         ('VERIFIED', addon_fee))
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        if both_buy:
            with self.subTest(evidence='orphan after only one seat was paid'), transaction.atomic():
                debit = Transaction.objects.create(wallet=Wallet.objects.get(user=second), amount=-1,
                    coin_units_per_coin=100, balance_before=1, balance_after=0, tx_type=Transaction.TxType.REFUND,
                    remark=f'订单 {order.order_no} 加购退款承担')
                Transaction.objects.filter(pk=debit.pk).update(created_at=boundary)
                self.assertEqual(fee_period(initial_month)['net_coin_hundredths'], addon_fee)
                self.assertEqual(fee_period(following_month)['pending_refund_order_ids'], [order.pk])
                transaction.set_rollback(True)
        with transaction.atomic():
            order.platform_service_fees.all().delete()
            self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            paid.settlements.all().delete()
            self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
            transaction.set_rollback(True)
        with transaction.atomic():
            Transaction.objects.filter(pk=payout.shop_income_transaction_id).update(created_at=payout.settled_at - timedelta(seconds=1))
            self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
            transaction.set_rollback(True)
        self.login(second)
        breakdown = self.ok(self.client.get(path + 'settlement-breakdown/'))
        self.assertEqual(breakdown['totals']['posted_income_raw'], 1395 + addon_income - returned)
        self.assertEqual(len(breakdown['addon_earnings']), 1)
        self.login(self.provider)
        breakdown = self.ok(self.client.get(path + 'settlement-breakdown/'))
        self.assertEqual(breakdown['totals']['posted_income_raw'], 0)
        self.assertEqual(len(breakdown['addon_earnings']), len(seat_payments))

        self.enterContext(self._fee_test_clock(boundary + timedelta(minutes=15)))
        if late_returned:
            apply_refund((followup_returned or late_returned) - intermediate_returned)
            self.enterContext(self._fee_test_clock(boundary + timedelta(minutes=30)))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(paid.settlements.count(), 1)
        if share_pending:
            self.login(self.admin)
            for execute, receipt in executions:
                self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        expected_fees = {
            order.precise_settlement.payment_id: 30, paid.buyer_transaction_id: addon_fee,
        }
        teammate_fee = 0
        if teammate_payment:
            teammate_fee = (amount_raw - late_returned) // 100
            expected_fees[teammate_payment.buyer_transaction_id] = teammate_fee
            teammate_settlement = teammate_payment.settlements.get()
            if share_pending:
                self.assertIsNone(teammate_settlement.income_transaction_id)
                supporting = supporting_payment.settlements.get()
                supporting_returned = 0 if independent_followup else followup_returned
                self.assertEqual((supporting.amount, supporting.income_transaction.wallet.user_id),
                                 (addon_income - addon_shop - supporting_returned, self.provider.pk))
                donor_fee = (amount_raw - supporting_returned) // 100
                expected_fees[supporting_payment.buyer_transaction_id] = donor_fee
                teammate_fee += donor_fee
            else:
                self.assertEqual(teammate_settlement.income_transaction.wallet.user_id, self.provider.pk)
            if independent_payment:
                independent = independent_payment.settlements.get()
                self.assertEqual((independent.amount, independent.income_transaction.wallet.user_id),
                                 (addon_income - followup_returned, self.provider.pk))
                independent_fee = (amount_raw - followup_returned) // 100
                expected_fees[independent_payment.buyer_transaction_id] = independent_fee
                teammate_fee += independent_fee
            if mixed_teammate:
                mixed_shop = addon_shop if share_pending else addon_shop - 200
                self.assertEqual((teammate_settlement.amount, teammate_settlement.shop_income_transaction.amount),
                                 (max(addon_income - late_returned, 0), mixed_shop))
                refund = teammate_payment.refund_records.get()
                self.assertIsNone(refund.provider_transaction_id)
                self.assertFalse(refund.deposit_deficits.exists())
                if not share_pending:
                    self.assertEqual(list(refund.earning_deductions.values_list('payment_id', flat=True)),
                                     [teammate_payment.pk])
                from console.roi_period import period_revenue, service_payment_cost

                initial_start, _ = month_bounds(initial_month)
                _, following_end = month_bounds(following_month)
                early_sales = 300 + amount_raw * (1 + len(seat_payments)) // 10
                early_refund = (late_returned if followup_returned else 0) + intermediate_returned
                later_refund = (followup_returned or late_returned) - intermediate_returned
                self.assertEqual(period_revenue(initial_start, boundary)['net_units'], early_sales - early_refund // 10)
                self.assertEqual(period_revenue(boundary, following_end)['net_units'], -(later_refund // 10))
                early_cost = service_payment_cost(order, initial_start, boundary)
                later_cost = service_payment_cost(order, boundary, following_end)
                self.assertEqual((early_cost['provider'], early_cost['gift_compensation']),
                                 (2790 + addon_income * (1 + len(seat_payments)) - early_refund,
                                  20 * (int(mixed_supporting) + int(not followup_returned))))
                self.assertEqual((later_cost['provider'], later_cost['gift_compensation']),
                                 (-later_refund, -20 if share_pending and not followup_returned else 0))
        self.assertEqual({fee.payment_id: fee.fee_coin_hundredths for fee in order.platform_service_fees.all()}, expected_fees)
        next_fee = 30 + teammate_fee
        self.assertEqual((fee_period(initial_month)['net_coin_hundredths'], fee_period(following_month)['net_coin_hundredths']),
                         (addon_fee, next_fee))
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], next_fee + addon_fee)
        posted_balances = (Wallet.objects.get(user=self.provider).balance, Wallet.objects.get(user=second).balance,
                           Wallet.objects.get(pk=shop.pk).balance)
        self.assertEqual(posted_balances,
                         (1395 + addon_income * len(seat_payments) - late_returned - followup_returned,
                          1395 + addon_income - returned,
                          210 + addon_shop * (1 + len(seat_payments))
                          - 200 * (int(mixed_teammate and not share_pending) + int(mixed_supporting))))
        if mixed_teammate and share_pending:
            principal_lots = [lot for payment in (paid, *seat_payments)
                              for lot in payment.allocations.filter(kind='PREPAID')]
            retained_principal = 3000 + sum(lot.amount - lot.refunded_amount for lot in principal_lots)
            self.assertEqual(retained_principal, 3000 + amount_raw * len(seat_payments)
                             - followup_returned - 200 * int(mixed_supporting))
            self.assertEqual(sum(posted_balances), retained_principal)
        if late_returned:
            refund = refund_payment.refund_records.get(pk=executions[-1][1]['refund_id'])
            credit = refund.buyer_transaction
            if refund_payment == independent_payment:
                from orders.addon_payment import verify_receipt

                share = order.precise_settlement.shares.get(provider=self.provider)
                with self.subTest(evidence='refund after its own seat matured'), transaction.atomic():
                    earlier = refund.created_at - timedelta(microseconds=1)
                    type(share).objects.filter(pk=share.pk).update(posted_at=earlier)
                    type(share.assignment).objects.filter(pk=share.assignment_id).update(settled_at=earlier)
                    SettlementClockEvidence.objects.filter(order=order, subject_id=share.pk,
                        subject_type='PRECISE_SHARE', operation='PERSON').update(observed_at=earlier)
                    with self.assertRaisesMessage(ValidationError, '加购退款晚于原收益成熟时点'):
                        verify_receipt(refund_payment)
                    transaction.set_rollback(True)
                with self.subTest(evidence='original clock conflicts with the seat'), transaction.atomic():
                    SettlementClockEvidence.objects.filter(order=order, subject_id=share.pk,
                        subject_type='PRECISE_SHARE', operation='PERSON').update(observed_at=refund.created_at)
                    self.assertEqual(period_revenue(initial_start, boundary)['net_units'], 1200)
                    with self.assertRaisesMessage(ValidationError, '双陪加购的逐席入账时钟待核对'):
                        verify_receipt(refund_payment)
                    self.assertIsNone(period_revenue(boundary, following_end)['net_units'])
                    transaction.set_rollback(True)
                with self.subTest(evidence='application clock trails the store database'), transaction.atomic():
                    Transaction.objects.filter(pk=share.income_transaction_id).update(
                        created_at=share.posted_at - timedelta(seconds=30))
                    verify_receipt(refund_payment)
                    self.assertEqual(period_revenue(boundary, following_end)['net_units'], -270)
                    transaction.set_rollback(True)
            if share_pending:
                from console.roi_period import service_payment_cost

                initial_start, _ = month_bounds(initial_month)
                _, following_end = month_bounds(following_month)
                early_cost = (2790 + (1 + len(seat_payments)) * addon_income
                              - (late_returned if followup_returned else 0) - intermediate_returned)
                later_cost = -((followup_returned or late_returned) - intermediate_returned)
                self.assertEqual(service_payment_cost(order, initial_start, boundary)['provider'], early_cost)
                self.assertEqual(service_payment_cost(order, boundary, following_end)['provider'], later_cost)
                with transaction.atomic():
                    deduction = refund.earning_deductions.order_by('pk').first()
                    type(deduction).objects.filter(pk=deduction.pk).update(amount=deduction.amount + 1)
                    self.assertEqual(fee_period(initial_month)['net_coin_hundredths'], addon_fee)
                    self.assertEqual(service_payment_cost(order, initial_start, boundary)['provider'], early_cost)
                    self.assertEqual(fee_period(following_month)['pending_accrual_order_ids'], [order.pk])
                    self.assertIsNone(service_payment_cost(order, boundary, following_end))
                    if intermediate_returned:
                        self.assertEqual(period_revenue(initial_start, boundary)['net_units'], 710)
                        self.assertIsNone(period_revenue(boundary, following_end)['net_units'])
                    transaction.set_rollback(True)
                if followup_returned:
                    with self.subTest(evidence='later refund debit after a verified followup'), transaction.atomic():
                        debit = Transaction.objects.create(wallet=Wallet.objects.get(user=second), amount=-1,
                            coin_units_per_coin=100, balance_before=1, balance_after=0, tx_type=Transaction.TxType.REFUND,
                            remark=f'订单 {order.order_no} 加购退款承担')
                        Transaction.objects.filter(pk=debit.pk).update(created_at=following_end)
                        self.assertEqual(fee_period(following_month)['net_coin_hundredths'], next_fee)
                        self.assertEqual(service_payment_cost(order, boundary, following_end)['provider'], later_cost)
                        transaction.set_rollback(True)
                    with self.subTest(evidence='later unlinked purchase debit'), transaction.atomic():
                        debit = Transaction.objects.create(wallet=paid.buyer_transaction.wallet, amount=-1,
                            coin_units_per_coin=100, balance_before=1, balance_after=0, tx_type=Transaction.TxType.PAY,
                            remark=f'订单 {order.order_no} 加购支付')
                        Transaction.objects.filter(pk=debit.pk).update(created_at=following_end)
                        from orders.addon_payment import has_later_unlinked_precise_addon_debit

                        with patch('django.utils.timezone.now', return_value=following_end + timedelta(minutes=1)):
                            self.assertTrue(has_later_unlinked_precise_addon_debit(order, boundary))
                            self.assertEqual(service_payment_cost(order, initial_start, boundary)['provider'], early_cost)
                            self.assertEqual(service_payment_cost(order, boundary, following_end)['provider'],
                                             later_cost)
                            self.assertIsNone(service_payment_cost(order, following_end, following_end + timedelta(days=31)))
                        transaction.set_rollback(True)
            with transaction.atomic():
                Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10)
                self.assertEqual(fee_period(initial_month)['net_coin_hundredths'], addon_fee)
                self.assertEqual(fee_period(following_month)['pending_accrual_order_ids'], [order.pk])
                self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
                transaction.set_rollback(True)
            with self.subTest(evidence='wallet debit wrongly linked to pending-only refund'), transaction.atomic():
                debit = Transaction.objects.create(wallet=Wallet.objects.get(user=self.provider), amount=-1,
                    coin_units_per_coin=100, balance_before=1, balance_after=0, tx_type=Transaction.TxType.REFUND,
                    remark=f'订单 {order.order_no} 加购退款承担')
                Transaction.objects.filter(pk=debit.pk).update(created_at=credit.created_at)
                type(refund).objects.filter(pk=refund.pk).update(provider_transaction=debit)
                self.assertEqual(fee_period(initial_month)['net_coin_hundredths'], addon_fee)
                self.assertEqual(fee_period(following_month)['pending_accrual_order_ids'], [order.pk])
                self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
                debit_month = (following_month + timedelta(days=32)).replace(day=1)
                debit_start, _ = month_bounds(debit_month)
                Transaction.objects.filter(pk=debit.pk).update(created_at=debit_start)
                self.assertEqual(fee_period(debit_month)['pending_refund_order_ids'], [order.pk])
                transaction.set_rollback(True)
            if mixed_teammate:
                from wallet.models import RefundDepositDeficit

                with self.subTest(evidence='later cash deposit debit linked to an older refund'), transaction.atomic():
                    debit_month = (following_month + timedelta(days=32)).replace(day=1)
                    debit_start, _ = month_bounds(debit_month)
                    debit = Transaction.objects.create(wallet=shop, order=order, amount=-1,
                        coin_units_per_coin=100, balance_before=1, balance_after=0, tx_type=Transaction.TxType.DEPOSIT_INCOME,
                        remark=f'加购退款 {refund.pk} 直接扣陪玩押金')
                    Transaction.stamp_posting(debit_start, debit)
                    account = self.accounts[self.provider.pk]
                    gap = RefundDepositDeficit.objects.create(addon_refund=refund, profile=self.provider.escort_profile,
                        account=account, account_business_cycle=account.business_cycle, amount=1, remaining=1,
                        coin_units_per_coin=100, remaining_coin_units_per_coin=100, source_kind='DIRECT',
                        direct_key='isolated-team-addon-cash-debit', source_store_transaction=debit)
                    RefundDepositDeficit.objects.filter(pk=gap.pk).update(created_at=debit_start)
                    self.assertEqual(fee_period(debit_month)['pending_refund_order_ids'], [order.pk])
                    self.assertEqual(fee_period(initial_month)['net_coin_hundredths'], addon_fee)
                    self.assertEqual(fee_period(following_month)['net_coin_hundredths'], next_fee)
                    self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
                    transaction.set_rollback(True)
        with transaction.atomic():
            order.platform_service_fees.filter(payment=paid.buyer_transaction).delete()
            self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
            self.assertEqual(fee_period(following_month)['net_coin_hundredths'], next_fee)
            transaction.set_rollback(True)
        plan = order.precise_settlement
        later_credits = [plan.shares.get(provider=self.provider).income_transaction_id, plan.shop_transaction_id]
        if teammate_payment and not share_pending:
            later_credits.append(teammate_payment.settlements.get().income_transaction_id)
        if supporting_payment:
            later_credits.append(supporting_payment.settlements.get().income_transaction_id)
        if independent_payment:
            later_credits.append(independent_payment.settlements.get().income_transaction_id)
        for txn_id in later_credits:
            with self.subTest(later_credit=txn_id), transaction.atomic():
                Transaction.objects.filter(pk=txn_id).update(coin_units_per_coin=10)
                self.assertEqual((fee_period(initial_month)['status'], fee_period(initial_month)['net_coin_hundredths']),
                                 ('VERIFIED', addon_fee))
                self.assertEqual(fee_period(following_month)['pending_accrual_order_ids'], [order.pk])
                self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
                transaction.set_rollback(True)
        with transaction.atomic():
            Transaction.objects.filter(pk=later_credits[0]).update(created_at=boundary - timedelta(seconds=1))
            self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
            transaction.set_rollback(True)
        with transaction.atomic():
            Transaction.objects.filter(pk=payout.income_transaction_id).update(coin_units_per_coin=10)
            self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
            transaction.set_rollback(True)
        with transaction.atomic():
            report = ProviderReport.objects.get(order=order, provider=self.provider)
            ProviderReport.objects.filter(pk=report.pk).update(audited_at=report.audited_at + timedelta(seconds=1))
            self.assertEqual(fee_period(initial_month)['net_coin_hundredths'], addon_fee)
            self.assertEqual(fee_period(following_month)['pending_accrual_order_ids'], [order.pk])
            transaction.set_rollback(True)
        with transaction.atomic():
            early_share = plan.shares.get(provider=second)
            SettlementClockEvidence.objects.filter(order=order, subject_type='PRECISE_SHARE',
                operation='PERSON', subject_id=early_share.pk).update(observed_at=early_share.posted_at - timedelta(seconds=1))
            self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
            transaction.set_rollback(True)
        with self.subTest(evidence='main principal lot'), transaction.atomic():
            lot = order.point_allocations.get().lot
            self.assertNotEqual(lot.pk, paid.allocations.get().lot_id)
            type(lot).objects.filter(pk=lot.pk).update(coin_units_per_coin=10)
            self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            transaction.set_rollback(True)
        if both_buy:
            refund_only_month = (following_month + timedelta(days=32)).replace(day=1)
            refund_only_start, _ = month_bounds(refund_only_month)
            for person in (second, self.provider):
                with self.subTest(orphan_seat=person.pk), transaction.atomic():
                    debit = Transaction.objects.create(wallet=Wallet.objects.get(user=person), amount=-1,
                        coin_units_per_coin=100, balance_before=1, balance_after=0, tx_type=Transaction.TxType.REFUND,
                        remark=f'订单 {order.order_no} 加购退款承担')
                    Transaction.objects.filter(pk=debit.pk).update(created_at=boundary - timedelta(seconds=1))
                    self.assertEqual(fee_period(initial_month)['pending_accrual_order_ids'], [order.pk])
                    self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
                    Transaction.objects.filter(pk=debit.pk).update(created_at=refund_only_start)
                    self.assertEqual(fee_period(initial_month)['net_coin_hundredths'], addon_fee)
                    next_period = fee_period(following_month)
                    self.assertEqual(next_period['net_coin_hundredths'], next_fee, next_period)
                    self.assertEqual(fee_period(refund_only_month)['pending_refund_order_ids'], [order.pk])
                    transaction.set_rollback(True)

    def test_precise_two_person_mixed_deposits_validate_original_cycle_before_last_share(self):
        from wallet.club_rules import DEPOSIT_PERCENT_KEY, DEPOSIT_TARGET_KEY
        from wallet.deposit_amounts import deposit_pool_balance
        from wallet.models import PreciseEarningsDeposit
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        SystemConfig.objects.update_or_create(key=DEPOSIT_TARGET_KEY, defaults={
            'value': '{"cash_target": 40000, "earnings_target": 84, "version": 1}',
        })
        SystemConfig.objects.update_or_create(key=DEPOSIT_PERCENT_KEY, defaults={'value': '60'})
        order, second, shop = self._selected_two_person_order(deposit_modes=('EARNINGS', 'CASH'))
        self.assertEqual(order.service_deposit_percent, 60)
        SystemConfig.objects.filter(key=DEPOSIT_PERCENT_KEY).update(value='1')
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                         [('PAY', -3000), ('INCOME', 1395), ('DEPOSIT', -837), ('DEPOSIT_INCOME', 837)])
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 558)
        self.assertEqual(Wallet.objects.get(user=second).balance, 0)
        shop.refresh_from_db()
        self.assertEqual(deposit_pool_balance(shop), 837)
        deposit = PreciseEarningsDeposit.objects.get(income_transaction__order=order)
        cycle = deposit.account_business_cycle
        self.assertEqual((deposit.income_percent, deposit.paid_before, deposit.paid_after), (60, 0, 837))
        movements = Transaction.objects.filter(pk__in=(deposit.provider_transaction_id, deposit.store_transaction_id))
        markers = PreciseEarningsDeposit.objects.filter(pk=deposit.pk)
        movements.update(deposit_business_cycle=cycle + 1)
        markers.update(account_business_cycle=cycle + 1)
        approved = self._approve_precise_report(order, second)
        approved.refresh_from_db()
        self.assertEqual(approved.status, ProviderReport.Status.APPROVED)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 1)
        self.assertEqual(Wallet.objects.get(user=second).balance, 0)
        movements.update(deposit_business_cycle=cycle)
        markers.update(account_business_cycle=cycle)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(Wallet.objects.get(user=second).balance, 1395)
        shop.refresh_from_db()
        self.assertEqual((shop.balance, deposit_pool_balance(shop)), (1047, 837))
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, 210)

    def test_precise_two_earnings_deposits_share_one_store_pool(self):
        from wallet.club_rules import DEPOSIT_PERCENT_KEY, DEPOSIT_TARGET_KEY
        from wallet.deposit_amounts import deposit_pool_balance
        from wallet.models import PreciseEarningsDeposit
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        SystemConfig.objects.update_or_create(key=DEPOSIT_TARGET_KEY, defaults={
            'value': '{"cash_target": 40000, "earnings_target": 84, "version": 1}',
        })
        SystemConfig.objects.update_or_create(key=DEPOSIT_PERCENT_KEY, defaults={'value': '60'})
        order, second, shop = self._selected_two_person_order(deposit_modes=('EARNINGS', 'EARNINGS'))
        for provider in (self.provider, second):
            self._approve_precise_report(order, provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        postings = PreciseEarningsDeposit.objects.filter(income_transaction__order=order).order_by('profile_id')
        self.assertEqual(list(postings.values_list('profile__account_id', 'paid_after', 'income_percent')),
                         [(self.accounts[self.provider.pk].pk, 837, 60), (self.accounts[second.pk].pk, 837, 60)])
        self.assertEqual(list(Wallet.objects.filter(user__in=(self.provider, second)).order_by('user_id')
                              .values_list('balance', flat=True)), [558, 558])
        shop.refresh_from_db()
        self.assertEqual((shop.balance, deposit_pool_balance(shop)), (1884, 1674))
        self.assertEqual(sum(order.transactions.values_list('amount', flat=True)), 0)

    def test_legacy_two_person_order_settles_after_recipient_unit_switch(self):
        from console.deposit_clearance import clearance_evidence
        from orders.refunds import RefundError, build_refund_plan
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        order, second, shop = self._selected_two_person_order(coin_units_per_coin=10)
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        first = order.transactions.get(tx_type='INCOME')
        self.assertEqual((first.amount, first.coin_units_per_coin), (140, 10))
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())

        wallets = Wallet.objects.filter(user__in=(self.provider, second)).values_list('pk', 'balance')
        for wallet_id, balance in list(wallets):
            Wallet.objects.filter(pk=wallet_id).update(coin_units_per_coin=100, balance=balance * 10)
        Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=100)
        Transaction.objects.filter(pk=first.pk).update(balance_after=first.balance_after + 1)
        self._approve_precise_report(order, second)
        confirm_due_consumption()
        self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 1)
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        Transaction.objects.filter(pk=first.pk).update(balance_after=first.balance_after)
        payment = order.transactions.get(tx_type='PAY')
        unrelated = Transaction.objects.get(wallet_id=payment.wallet_id, tx_type='TOPUP')
        Transaction.objects.filter(pk=unrelated.pk).update(reversal_of_id=payment.pk)
        confirm_due_consumption()
        self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 1)
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        Transaction.objects.filter(pk=unrelated.pk).update(reversal_of_id=None)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -300, 10), ('INCOME', 140, 10), ('INCOME', 1400, 100), ('SHOP_INCOME', 200, 100)])
        for provider in (self.provider, second):
            wallet = Wallet.objects.get(user=provider)
            self.assertEqual(wallet.balance, 1400)
            clearance = clearance_evidence(provider.escort_profile, wallet)
            self.assertTrue(clearance.has_business)
            self.assertFalse(clearance.needs_review)
        with self.assertRaisesMessage(RefundError, '已入账的百分位收益须按原分账凭证核对退款'):
            build_refund_plan(order)
        self.login(second)
        breakdown = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual(breakdown['totals']['posted_income_raw'], 140)
        self.assertEqual(breakdown['transaction_refs'][0]['coin_units_per_coin'], 100)
        report_data = next(row for row in self.ok(self.client.get('/api/wallet/reports/')) if row['order_id'] == order.pk)
        self.assertEqual((report_data['settlement_status'], report_data['expected_income']), ('SETTLED', 140))
        self.login(self.boss)
        self.assertEqual(self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['settlement_status'], 'SETTLED')
        shop_entry = order.transactions.get(tx_type='SHOP_INCOME')
        recipient_wallet = Wallet.objects.get(user=second)
        Transaction.objects.filter(pk=shop_entry.pk).update(tx_type='INCOME', wallet=recipient_wallet)
        self.assertTrue(clearance_evidence(second.escort_profile, recipient_wallet).needs_review)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_precise_selected_single_pays_original_commission_on_maturity(self):
        from orders.tests.factories import make_order
        from stores.db import transaction
        from wallet.models import RefundDepositIncomeApplication, get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        profile = self.provider.escort_profile
        profile.deposit_mode = 'CASH'
        profile.deposit_paid = profile.effective_deposit_required
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        provider_wallet = get_wallet(account=profile.account, user=self.provider)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk__in=(provider_wallet.pk, shop.pk)).update(coin_units_per_coin=100)
        self.service.price, self.service.commission_rate = 150, 7
        self.service.save(update_fields=['price', 'commission_rate'])
        self.ok(self.recharge())
        Wallet.objects.filter(account=self.accounts[self.boss.pk]).update(
            coin_units_per_coin=100, balance=210000, total_recharge=200000, total_gift=10000,
        )
        self.login(self.boss)
        payload = {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'precise-single-service',
        }
        result = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
        order = Order.objects.get(pk=result['id'])
        self.assertEqual((order.amount, order.providers.get().commission_rate), (150, 7))
        self.service.commission_rate = 19
        self.service.save(update_fields=['commission_rate'])
        repeated = self.client.post('/api/orders/create/', payload, format='json')
        self.assertEqual((repeated.status_code, repeated.data['errorCode']), (409, 'FUND_ALREADY_PROCESSED'))
        self.assertEqual(repeated.data['fundResult']['data'], result)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'player_dashboard:view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        pending_board = self.ok(self.client.get('/api/admin/dashboard/player'))
        self.assertEqual(pending_board['rank']['income'], [])
        self.assertEqual(pending_board['income_review']['order_count'], 0)
        self.assertEqual(pending_board['rank']['amount'][0]['value'], 150)
        self.finish(order)
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -1500, 100), ('INCOME', 1395, 100), ('SHOP_INCOME', 105, 100)])
        application = RefundDepositIncomeApplication.objects.get(source_transaction=order.transactions.get(tx_type='INCOME'))
        self.assertEqual((application.available_amount, application.applied_amount), (1395, 0))
        self.assertFalse(application.repayments.exists())
        provider_wallet.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((provider_wallet.balance, shop.balance), (1395, 105))
        self.login(self.admin)
        board = self.ok(self.client.get('/api/admin/dashboard/player'))
        self.assertEqual((board['income_coin_units_per_coin'], board['rank']['income'][0]['value']), (100, 1395))
        with transaction.atomic():
            order.transactions.filter(tx_type='INCOME').update(coin_units_per_coin=10)
            disputed = self.ok(self.client.get('/api/admin/dashboard/player'))
            self.assertEqual((disputed['rank']['income'], disputed['income_review']['order_count']), ([], 1))
            transaction.set_rollback(True)
        make_order(self.boss, service=self.service, customer_account=self.accounts[self.boss.pk],
                   provider=self.provider, provider_account=profile.account, amount=10, provider_income=6,
                   status='COMPLETED', payment_status='PAID')
        mixed = self.ok(self.client.get('/api/admin/dashboard/player'))
        self.assertEqual([row['value'] for row in mixed['rank']['income']], [1455])
        self.assertEqual([row['value'] for row in mixed['rank']['count']], [2])
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=True), transaction.atomic():
            SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
            switched = self.ok(self.client.get('/api/admin/dashboard/player'))
            self.assertEqual((switched['kpi']['coin_units_per_coin'], switched['kpi']['total_amount'],
                              switched['rank']['amount'][0]['value'], switched['rank']['income'][0]['value']),
                             (100, 1600, 1600, 1455))
            transaction.set_rollback(True)

    def test_precise_round_completion_returns_unplayed_rounds_and_accrues_on_retained_price(self):
        self.exercise_precise_round_completion(commission_rate=0, provider_earned=6000, shop_earned=0)

    def test_precise_round_completion_reprices_original_commission_on_retained_rounds(self):
        self.exercise_precise_round_completion(commission_rate=7, provider_earned=5580, shop_earned=420)

    def test_precise_round_completion_with_no_finished_rounds_refunds_everything_with_no_fee(self):
        self.exercise_precise_round_completion(commission_rate=7, provider_earned=0, shop_earned=0, completed_rounds=0)

    @override_settings(EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False,
                       PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def exercise_precise_round_completion(self, *, commission_rate, provider_earned, shop_earned, completed_rounds=3):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import ordinary_negotiation_cost
        from engagement.models import OrderPointAllocation
        from stores.db import transaction
        from wallet.models import get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        self.authorize_platform_service_fee_store()
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        self.service.price, self.service.price_unit, self.service.commission_rate = 200, '局', commission_rate
        self.service.save(update_fields=['price', 'price_unit', 'commission_rate'])
        profile = self.provider.escort_profile
        profile.deposit_mode = 'CASH'
        profile.save(update_fields=['deposit_mode'])
        buyer = get_wallet(user=self.boss, account=self.accounts[self.boss.pk])
        earner = get_wallet(user=self.provider, account=profile.account)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk__in=(buyer.pk, earner.pk, shop.pk)).update(coin_units_per_coin=100)
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'wallet:adjust']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/wallets/{buyer.pk}/adjust/', {
            'amount': 10000, 'coin_units_per_coin': 100, 'balance_kind': 'PREPAID',
            'remark': '隔离局单原付款本金', 'client_request_id': 'early-rounds-principal',
        }, format='json'))
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': profile.account_id, 'game_rounds': 5,
            'support_contact_id': self.card.pk, 'client_request_id': 'early-rounds-payment',
        }, format='json'))['id']
        order = Order.objects.get(pk=order_id)
        self.service.commission_rate = 20
        self.service.save(update_fields=['commission_rate'])
        retained_value = 2000 * completed_rounds
        returned = 10000 - retained_value
        fee_amount = retained_value // 100
        base = f'/api/orders/orders/{order.pk}/'
        self.login(self.provider)
        self.ok(self.client.post(base + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
        for user, key in ((self.boss, 'buyer'), (self.provider, 'provider')):
            self.login(user)
            confirmed = self.client.post(base + 'early-completion/rounds/', {
                'completed_rounds': completed_rounds, 'client_request_id': f'early-rounds-{key}',
            }, format='json')
            self.assertEqual(confirmed.status_code, 201, confirmed.data)
        self.assertEqual(confirmed.data['data']['state'], 'AGREED')
        self.login(self.admin)
        past_admin = self.client.post(f'/api/admin/orders/{order.pk}/complete/', {}, format='json')
        self.assertNotEqual(past_admin.data['code'], 0, past_admin.data)
        self.login(self.provider)
        with transaction.atomic():
            order.transactions.filter(tx_type='PAY').update(coin_units_per_coin=10)
            refused = self.client.post(base + 'complete/', {
                'completion_image': flow.screenshot(), 'client_request_id': 'early-rounds-complete',
            }, format='multipart')
            self.assertNotEqual(refused.data['code'], 0, refused.data)
            self.assertEqual(Order.objects.get(pk=order.pk).status, 'IN_SERVICE')
            self.assertFalse(order.refund_records.exists())
            transaction.set_rollback(True)
        self.ok(self.client.post(base + 'complete/', {
            'completion_image': flow.screenshot(), 'client_request_id': 'early-rounds-complete',
        }, format='multipart'))
        replay = self.ok(self.client.post(base + 'complete/', {
            'completion_image': flow.screenshot(), 'client_request_id': 'early-rounds-complete',
        }, format='multipart'))
        self.assertTrue(replay['request_replayed'])
        order.refresh_from_db()
        buyer.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, buyer.balance),
                         ('COMPLETED', 'PARTIALLY_REFUNDED' if completed_rounds else 'REFUNDED', returned))
        with override_settings(EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=False):
            applied = self.ok(self.client.get(base + 'early-completion/rounds/'))
        self.assertEqual((applied['state'], applied['refund_amount'], applied['refund_coins'], applied['coin_units_per_coin']),
                         ('APPLIED', returned, returned // 100, 100))
        refund = order.refund_records.get()
        self.assertEqual((refund.pk, verify_refund_wallet_event(refund).pk), (applied['refund_id'], refund.customer_transaction_id))
        if commission_rate:
            terms = refund.benefit_effects['rounds_completion']
            self.assertEqual((terms['commission_rate'], terms['retained_coin_hundredths'],
                              terms['provider_coin_hundredths'], terms['shop_coin_hundredths']),
                             (commission_rate, retained_value, provider_earned, shop_earned))
        self.assertEqual(sum(OrderPointAllocation.objects.filter(order=order).values_list('refunded_amount', flat=True)), returned)
        self.assertFalse(order.platform_service_fees.exists())
        if not completed_rounds:
            from engagement.retirement import _has_unsettled_orders

            self.assertTrue(_has_unsettled_orders(Order.objects.filter(pk=order.pk)))
            self.assertEqual(self.ok(self.client.get(base))['settlement_status'], 'WAITING')
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        postings = [('PAY', -10000, 100), ('REFUND', returned, 100)]
        if provider_earned:
            postings.append(('INCOME', provider_earned, 100))
        if shop_earned:
            postings.append(('SHOP_INCOME', shop_earned, 100))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         postings)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                         (10000, retained_value, fee_amount))
        self.assertEqual(fee.status, 'ACCRUED' if completed_rounds else 'NOT_DUE')
        order.refresh_from_db()
        if not completed_rounds:
            plan = order.precise_settlement
            share = plan.shares.get()
            self.assertEqual((plan.zero_completion_refund_id, share.zero_completion_refund_id), (refund.pk, refund.pk))
            self.assertFalse(_has_unsettled_orders(Order.objects.filter(pk=order.pk)))
            self.login(self.provider)
            self.assertEqual(self.ok(self.client.get(base))['settlement_status'], 'SETTLED')
            with transaction.atomic():
                order.transactions.filter(pk=refund.customer_transaction_id).update(created_at=fee.settled_at + timedelta(days=1))
                self.assertEqual(self.ok(self.client.get(base))['settlement_status'], 'REVIEW')
                self.assertTrue(_has_unsettled_orders(Order.objects.filter(pk=order.pk)))
                transaction.set_rollback(True)
            with transaction.atomic():
                order.refund_records.filter(pk=refund.pk).update(benefit_effects={})
                self.assertEqual(self.ok(self.client.get(base))['settlement_status'], 'REVIEW')
                self.assertTrue(_has_unsettled_orders(Order.objects.filter(pk=order.pk)))
                transaction.set_rollback(True)
        cost = ordinary_negotiation_cost(order, order.transactions.get(tx_type='PAY').created_at,
                                         fee.settled_at + timedelta(seconds=1))
        self.assertEqual((cost['provider'], cost['coin_units_per_coin']), (provider_earned, 100))
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], fee_amount)
        month = {'month': timezone.localtime(fee.settled_at).strftime('%Y-%m')}
        period = '/api/admin/orders/platform-service-fees/'
        self.assertEqual(self.ok(self.client.get(period, month))['net_coin_hundredths'], fee_amount)
        if commission_rate and completed_rounds:
            for kind in ('INCOME', 'SHOP_INCOME'):
                with self.subTest(kind=kind), transaction.atomic():
                    order.transactions.filter(tx_type=kind).update(created_at=refund.created_at)
                    self.assertIsNone(self.ok(self.client.get(period, month))['net_coin_hundredths'])
                    transaction.set_rollback(True)
        with transaction.atomic():
            order.early_rounds_confirmations.filter(party='BOSS').update(completed_rounds=2)
            self.assertIsNone(self.ok(self.client.get(period, month))['net_coin_hundredths'])
            self.login(self.boss)
            self.assertEqual(self.client.get(base + 'early-completion/rounds/').status_code, 409)
            transaction.set_rollback(True)

    @override_settings(BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_selected_single_uses_original_fixed_commission(self):
        self.exercise_precise_fixed_commission()

    @override_settings(BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_precise_selected_fixed_commission_uses_only_principal_with_cash_deposit(self):
        self.exercise_precise_fixed_commission(source='global')

    def exercise_precise_fixed_commission(self, source='service'):
        from orders.commission import FIXED_KEY, TYPE_KEY
        from wallet.models import get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours":0,"income_freeze_hours":0,"version":1}',
        })
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'CASH', profile.effective_deposit_required
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        provider_wallet = get_wallet(account=profile.account, user=self.provider)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk__in=(provider_wallet.pk, shop.pk)).update(coin_units_per_coin=100)
        self.service.price = 300
        if source == 'service':
            self.service.commission_type = 'FIXED'
            self.service.commission_fixed = 73
            self.service.commission_override = True
        else:
            SystemConfig.objects.update_or_create(key=TYPE_KEY, defaults={'value': 'FIXED'})
            SystemConfig.objects.update_or_create(key=FIXED_KEY, defaults={'value': '73'})
        self.service.save(update_fields=['price', 'commission_type', 'commission_fixed', 'commission_override'])
        self.ok(self.recharge())
        Wallet.objects.filter(account=self.accounts[self.boss.pk]).update(
            coin_units_per_coin=100, balance=210000, total_recharge=200000, total_gift=10000)
        self.login(self.boss)
        payload = {'service_id': self.service.pk, 'provider_id': profile.account_id, 'support_contact_id': self.card.pk,
                   'client_request_id': 'precise-fixed-order', 'expected_amount': 3000, 'coin_units_per_coin': 100}
        quote = self.ok(self.client.post('/api/orders/quote/', payload, format='json'))
        self.assertEqual((quote['amount'], quote['coin_units_per_coin'], quote['balance_sufficient']), (3000, 100, True))
        if source == 'global':
            from orders.paid_service_scope import verify

            SystemConfig.objects.filter(key=TYPE_KEY).update(value='PERCENT')

            def change_rule_before_checkout_lock(*args):
                verify(*args)
                SystemConfig.objects.filter(key=TYPE_KEY).update(value='FIXED')

            with patch('orders.views.verify_paid_scope', side_effect=change_rule_before_checkout_lock):
                changed = self.client.post('/api/orders/create/', payload, format='json')
            self.assertEqual((changed.status_code, changed.data['errorCode']), (409, 'COMMISSION_CHANGED'), changed.data)
            mixed = self.client.post('/api/orders/create/', {**payload, 'gift_balance_amount': 100}, format='json')
            self.assertEqual((mixed.status_code, mixed.data['errorCode']), (409, 'WALLET_PAYMENT_UNAVAILABLE'))
        else:
            Wallet.objects.filter(pk=provider_wallet.pk).update(coin_units_per_coin=10)
            wallet_unavailable = self.client.post('/api/orders/create/', payload, format='json')
            self.assertEqual((wallet_unavailable.status_code, wallet_unavailable.data['errorCode']),
                             (409, 'WALLET_PAYMENT_UNAVAILABLE'))
            Wallet.objects.filter(pk=provider_wallet.pk).update(coin_units_per_coin=100)
        self.assertFalse(Order.objects.exists())
        result = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
        order = Order.objects.get(pk=result['id'])
        self.assertEqual((order.amount, order.commission_type, order.commission_fixed), (300, 'FIXED', 73))
        original = order.precise_settlement.shares.get()
        self.assertEqual((original.provider_income, order.precise_settlement.shop_income,
                          original.commission_fixed, original.fixed_rule['source']), (2270, 730, 730, source))
        self.assertEqual(result['payment']['coin_units_per_coin'], 100)
        self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -3000)])

        if source == 'service':
            self.service.commission_fixed = 99
            self.service.save(update_fields=['commission_fixed'])
        else:
            SystemConfig.objects.filter(key=FIXED_KEY).update(value='99')
        replay = self.client.post('/api/orders/create/', payload, format='json')
        self.assertEqual((replay.status_code, replay.data['errorCode']), (409, 'FUND_ALREADY_PROCESSED'), replay.data)
        self.assertEqual(replay.data['fundResult']['data'], result)
        self.finish(order)
        self.login(self.admin)
        unsupported_refund = self.client.post(f'/api/admin/orders/{order.pk}/refund/', {
            'reason': '核对固定抽成履约后须走原承担流程',
            'client_request_id': 'fixed-in-service-refund',
        }, format='json')
        self.assertNotEqual(unsupported_refund.data['code'], 0, unsupported_refund.data)
        from stores.db import transaction
        with transaction.atomic():
            Order.objects.filter(pk=order.pk).update(in_service_at=None)
            unsupported_refund = self.client.post(f'/api/admin/orders/{order.pk}/refund/', {
                'reason': '原开工证据仍存在', 'client_request_id': 'fixed-refund-start-evidence',
            }, format='json')
            self.assertNotEqual(unsupported_refund.data['code'], 0, unsupported_refund.data)
            self.assertIn('已开工的百分位固定抽成订单', unsupported_refund.data['msg'])
            transaction.set_rollback(True)
        self.assertFalse(order.refund_records.exists())
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -3000, 100), ('INCOME', 2270, 100), ('SHOP_INCOME', 730, 100)])
        provider_wallet.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((provider_wallet.balance, shop.balance), (2270, 730))
        self.login(self.provider)
        provider_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((provider_order['settlement_status'], provider_order['precise_income']['posted_income']),
                         ('SETTLED', 2270))
        order.refresh_from_db()
        order.transactions.filter(tx_type=Transaction.TxType.INCOME).update(
            created_at=order.settled_at - timedelta(seconds=1))
        provider_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((provider_order['settlement_status'], provider_order['precise_income']['posted_income']),
                         ('REVIEW', None))

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_precise_single_agreed_full_refund_releases_original_principal_and_terminates_service(self):
        self.exercise_precise_full_negotiation()

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_precise_single_open_case_remains_executable_after_natural_completion(self):
        self.exercise_precise_full_negotiation(complete_before_agreement=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_precise_commissioned_full_refund_recovers_shortfall_from_provider_wallet_once(self):
        self.exercise_precise_full_negotiation(commission_rate=7)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_fixed_commission_full_refund_preserves_original_store_share(self):
        self.exercise_precise_full_negotiation(fixed_commission=73)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_zero_fixed_commission_full_refund_uses_original_unit(self):
        self.exercise_precise_full_negotiation(fixed_commission=0)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_full_price_fixed_commission_refund_requires_wallet_balance(self):
        self.exercise_precise_full_negotiation(fixed_commission=150)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True)
    def test_precise_single_partial_refund_keeps_exact_retained_income_and_original_store_share(self):
        self.exercise_precise_partial_refund()

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_default_principal_partial_refund_accrues_only_the_retained_original_price(self):
        self.authorize_platform_service_fee_store()
        order = self.exercise_precise_partial_refund()
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.payment_id, fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths),
                         (order.precise_settlement.payment_id, 1500, 1300, 13))
        self.assertFalse(fee.reversals.exists())
        detail = self._platform_service_fee_detail(order)
        self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('ACCRUED', 13))

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_fixed_commission_partial_refund_keeps_exact_retained_income(self):
        self.exercise_precise_partial_refund(fixed_commission=73)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_native_fixed_linear_rule(self):
        self.publish_refund_policy(1000)
        self.exercise_precise_partial_refund(fixed_commission=73, expected_charge=123)

    def exercise_precise_partial_refund(self, *, fixed_commission=None, expected_charge=200):
        from engagement.models import DefaultPaymentSource
        from orders.models import NegotiationExecution, OrderRefund
        from orders.tests.factories import make_order
        from stores.db import transaction
        from wallet.models import RefundDepositDeficit, get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        self.service.price, self.service.commission_rate = 150, 7
        cut = fixed_commission * 10 if fixed_commission is not None else 105
        original_income = 1500 - cut
        retained = original_income - expected_charge
        net_shop = cut - (200 - expected_charge)
        if fixed_commission is not None:
            self.service.commission_type = 'FIXED'
            self.service.commission_override = True
            self.service.commission_fixed = fixed_commission
        self.service.save(update_fields=['price', 'commission_rate', 'commission_type', 'commission_override',
                                         'commission_fixed'])
        self.ok(self.recharge())
        boss_account = self.accounts[self.boss.pk]
        provider_account = self.accounts[self.provider.pk]
        buyer = get_wallet(account=boss_account, user=self.boss)
        recipient = get_wallet(account=provider_account, user=self.provider)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk=buyer.pk).update(
            coin_units_per_coin=100, balance=210000, total_recharge=200000, total_gift=10000)
        Wallet.objects.filter(pk=recipient.pk).update(coin_units_per_coin=100, balance=17, frozen_amount=5000)
        Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=100)
        profile = self.provider.escort_profile
        profile.deposit_mode = 'CASH'
        profile.save(update_fields=['deposit_mode'])
        previous_day = timezone.now() - timedelta(days=7)
        historical = make_order(self.boss, service=self.service, customer_account=boss_account,
                                provider=self.provider, provider_account=provider_account, amount=10,
                                status='CANCELLED', payment_status='REFUNDED')
        old_refund = OrderRefund.objects.create(order=historical, amount=10, reason='已结清的旧押金缺口',
                                                created_at=previous_day)
        old_pool_debit = Transaction.objects.create(wallet=shop, order=historical, amount=-1,
            tx_type='DEPOSIT_INCOME', balance_before=1, balance_after=0)
        RefundDepositDeficit.objects.create(refund=old_refund, profile=profile, account=provider_account,
            account_business_cycle=provider_account.business_cycle, amount=1, remaining=0, closed_at=previous_day,
            source_kind='DIRECT', direct_key='precise-partial-closed-gap', source_store_transaction=old_pool_debit)
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': provider_account.pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'precise-partial-order',
            **({'coin_units_per_coin': 100, 'expected_amount': 1500} if fixed_commission is not None else {}),
        }, format='json'))['id']
        order = Order.objects.get(pk=order_id)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                 {'entry_image': flow.screenshot()}, format='multipart'))
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'roi:view', 'player_dashboard:view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order_id, 'affected_provider_account_ids': [provider_account.pk],
            'reason': '部分服务退款', 'client_request_id': 'precise-partial-case',
        }, format='json'))
        path = f'/api/admin/aftersales/{case["id"]}/negotiation-proposal/'
        preview = self.ok(self.client.get(path.replace('negotiation-proposal', 'negotiation-preview'),
                                          {'refund_units': 200, 'coin_units_per_coin': 100}))
        terms = preview['provider_terms'][0]
        self.assertEqual((terms['original_income_units'], terms['burden_units'], terms['retained_units'],
                          preview['rounding_to_store_units']), (original_income, expected_charge, retained, 0))
        body = {'request_id': 'precise-partial-proposal', 'expected_version': 0,
                'refund_units': 200, 'coin_units_per_coin': 100, 'explanation': '保留已完成部分服务',
                'provider_terms': [{'account_id': provider_account.pk, 'retained_units': retained}]}
        changed = {**body, 'provider_terms': [{'account_id': provider_account.pk, 'retained_units': retained - 5}]}
        self.assertNotEqual(self.client.post(path, changed, format='json').data['code'], 0)
        self.assertNotEqual(self.client.post(path, {**body, 'coin_units_per_coin': 10}, format='json').data['code'], 0)
        proposal = self.ok(self.client.post(path, body, format='json'))
        self.assertEqual(proposal['provider_terms'][0], terms)
        execute = path.replace('negotiation-proposal', 'negotiation-execution')
        payload = {'proposal_id': proposal['id'], 'client_request_id': 'precise-partial-execution'}
        self.assertNotEqual(self.client.post(execute, payload, format='json').data['code'], 0)
        self.assertFalse(order.refund_records.exists())
        for user in (self.boss, self.provider):
            self.login(user)
            user_path = f'/api/orders/orders/{order_id}/negotiation-proposal/'
            seen = self.ok(self.client.get(user_path))
            self.assertEqual(seen['provider_terms'][0], terms)
            self.ok(self.client.post(user_path, {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        result = self.ok(self.client.post(execute, payload, format='json'))
        execution = NegotiationExecution.objects.get(pk=result['execution_id'])
        share = execution.shares.get()
        self.assertEqual((share.coin_units_per_coin, share.pending_deduction, share.retained_income,
                          share.wallet_deduction, share.deposit_deduction), (100, expected_charge, retained, 0, 0))
        order.refresh_from_db()
        self.assertEqual((order.payment_status, Wallet.objects.get(pk=buyer.pk).balance), ('PARTIALLY_REFUNDED', 208700))
        recipient.refresh_from_db()
        self.assertEqual((recipient.balance, recipient.frozen_amount), (17, 5000))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')), [('PAY', -1500), ('REFUND', 200)])
        self.assertEqual(list(order.point_allocations.values_list('amount', 'refunded_amount', 'released')),
                         [(1500, 200, False)])
        pending = self.ok(self.client.get(f'/api/admin/orders/{order_id}/'))
        self.assertEqual((pending['settlement_status'], pending['precise_income']['provider_income']), ('WAITING', retained))
        pending_board = self.ok(self.client.get('/api/admin/dashboard/player'))
        self.assertEqual((pending_board['rank']['income'], pending_board['income_review']['order_count']), ([], 0))
        self.assertEqual(self.ok(self.client.post(execute, payload, format='json')), result)
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        with transaction.atomic():
            DefaultPaymentSource.objects.filter(pk=source.pk).update(refunded_amount=199)
            type(source.allocation).objects.filter(pk=source.allocation_id).update(refunded_amount=199)
            self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
            transaction.set_rollback(True)
        self.login(self.provider)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        # Let the real task perform the posting after these pre-posting reads.
        with patch('orders.services.settle_order', return_value=[]):
            self._approve_precise_report(order, self.provider)
        report.refresh_from_db()
        self.assertIsNone(Order.objects.get(pk=order_id).settled_at)
        self.login(self.provider)
        report_list = '/api/wallet/reports/'
        with transaction.atomic():
            ProviderReport.objects.filter(pk=report.pk).update(payout_amount=report.payout_amount + 1)
            displayed = next(row for row in self.ok(self.client.get(report_list)) if row['id'] == report.pk)
            self.assertEqual((displayed['settlement_status'], displayed['precise_income']['expected_income'],
                              displayed['precise_income']['posted_income']), ('REVIEW', None, None))
            detail = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
            self.assertEqual(detail['precise_income']['expected_income'], retained)
            transaction.set_rollback(True)
        displayed = next(row for row in self.ok(self.client.get(report_list)) if row['id'] == report.pk)
        self.assertEqual((displayed['settlement_status'], displayed['precise_income']['expected_income']),
                         ('WAITING', retained))
        self.login(self.admin)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -1500, 100), ('REFUND', 200, 100), ('INCOME', retained, 100), ('SHOP_INCOME', net_shop, 100)])
        recipient.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((recipient.balance, recipient.frozen_amount, shop.balance), (17 + retained, 5000, net_shop))
        self.assertEqual(self.ok(self.client.get(execute, payload)), result)
        share.refresh_from_db()
        with transaction.atomic():
            type(share).objects.filter(pk=share.pk).update(
                report_submitted_at=share.report_submitted_at + timedelta(microseconds=1))
            self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
            transaction.set_rollback(True)
        with transaction.atomic():
            Transaction.objects.create(wallet=recipient, order=order, tx_type='EARNINGS_FREEZE', amount=-1,
                coin_units_per_coin=100, balance_before=17 + retained, balance_after=16 + retained)
            self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
            transaction.set_rollback(True)
        confirmed = ConsumptionConfirmation.objects.get(order=order)
        self.assertEqual((confirmed.amount, confirmed.refunded_amount), (150, 20))
        admin = self.ok(self.client.get(f'/api/admin/orders/{order_id}/'))
        self.assertEqual((admin['settlement_status'], admin['precise_income']['provider_income'],
                          admin['precise_income']['shop_income']), ('SETTLED', retained, net_shop))
        posted_board = self.ok(self.client.get('/api/admin/dashboard/player'))
        self.assertEqual((posted_board['income_coin_units_per_coin'], posted_board['rank']['income'][0]['value']), (100, retained))
        with transaction.atomic():
            allocations = [{key: value for key, value in item.items() if key != 'coin_units_per_coin'}
                           for item in execution.refund.negotiated_allocation]
            OrderRefund.objects.filter(pk=execution.refund_id).update(
                recovered_coin_units_per_coin=10, negotiated_allocation=allocations)
            disputed = self.ok(self.client.get(f'/api/admin/orders/{order_id}/'))
            self.assertEqual(disputed['settlement_status'], 'REVIEW')
            self.assertIsNone(disputed['refund_summary']['recovered_amount'])
            self.assertIsNone(disputed['refund_summary']['records'][0]['wallet_credit'])
            transaction.set_rollback(True)
        day = timezone.localdate(execution.customer_transaction.created_at).isoformat()
        roi = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))
        self.assertEqual((roi['roas']['net_consumption_fen'], roi['operating']['provider_cost_fen'],
                          roi['operating']['realized_shop_income_fen']), (130, retained // 10, net_shop // 10))
        self.login(self.provider)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        self.assertEqual((detail['settlement_status'], detail['precise_income']['posted_income'],
                          detail['refund_summary']['net_income']), ('SETTLED', retained, retained))
        submitted = next(row for row in self.ok(self.client.get('/api/wallet/reports/')) if row['id'] == report.pk)
        self.assertEqual(submitted['precise_income']['posted_income'], retained)
        self.assertEqual(submitted['payout_amount'], retained // 10 if retained % 10 == 0 else None)
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=True):
            SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
            submitted = next(row for row in self.ok(self.client.get('/api/wallet/reports/')) if row['id'] == report.pk)
            refund = submitted['refund_summary']
            self.assertEqual((refund['amount'], refund['coin_units_per_coin'], refund['income_coin_units_per_coin'],
                              refund['records'][0]['negotiated_provider_retained']), (200, 100, 100, retained))
            self.assertNotIn('wallet_credit', refund['records'][0])
            self.login(self.admin)
            reviewed = self.ok(self.client.get(f'/api/admin/reports/{report.pk}/'))
            for row in (submitted, reviewed):
                self.assertEqual((row['amount'], row['coin_units_per_coin'], row['expected_income'], row['payout_amount'],
                                  row['commission_fixed']), (1500, 100, retained, retained, (fixed_commission or 0) * 10))
        self.login(self.boss)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        self.assertEqual((detail['settlement_status'], detail['refund_summary']['records'][0]['wallet_credit']['amount']),
                         ('SETTLED', 200))
        return order

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_native_fixed_full_rule(self):
        self.publish_refund_policy(1000)
        self.exercise_precise_full_negotiation(fixed_commission=73, expected_extra=150)

    def exercise_precise_full_negotiation(self, *, complete_before_agreement=False, commission_rate=0, fixed_commission=None, expected_extra=None):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import ordinary_negotiation_cost, period_revenue
        from engagement.models import DefaultPaymentSource
        from orders.models import NegotiationExecution, OrderWorkStint
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        precise_burden = fixed_commission is not None or commission_rate > 0
        deduction = fixed_commission * 10 if fixed_commission is not None else 1500 * commission_rate // 100
        pending = 1500 - deduction if precise_burden else 150
        if expected_extra is not None:
            deduction = expected_extra
        liability = pending + deduction if precise_burden else 1500
        self.service.price, self.service.commission_rate = 150, commission_rate
        if fixed_commission is not None:
            self.service.commission_type = 'FIXED'
            self.service.commission_override = True
            self.service.commission_fixed = fixed_commission
        self.service.save(update_fields=['price', 'commission_rate', 'commission_type',
                                         'commission_override', 'commission_fixed'])
        self.ok(self.recharge())
        account = self.accounts[self.boss.pk]
        buyer = Wallet.objects.get(account=account)
        Wallet.objects.filter(pk=buyer.pk).update(
            coin_units_per_coin=100, balance=210000, total_recharge=200000, total_gift=10000,
        )
        if precise_burden:
            from wallet.models import get_platform_wallet
            from wallet.services import get_wallet
            profile = self.provider.escort_profile
            profile.deposit_mode, profile.deposit_paid = 'CASH', profile.effective_deposit_required
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            provider_wallet = get_wallet(account=self.accounts[self.provider.pk], user=self.provider)
            shop_wallet = get_platform_wallet()
            Wallet.objects.filter(pk=provider_wallet.pk).update(
                coin_units_per_coin=100, balance=max(0, deduction - 1), frozen_amount=5000)
            Wallet.objects.filter(pk=shop_wallet.pk).update(coin_units_per_coin=100)
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'precise-negotiation-order',
            **({'coin_units_per_coin': 100, 'expected_amount': 1500} if fixed_commission is not None else {}),
        }, format='json'))['id']
        order = Order.objects.get(pk=order_id)
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, 208500)
        if fixed_commission is not None:
            self.service.commission_fixed = 99
            self.service.save(update_fields=['commission_fixed'])
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                 {'entry_image': flow.screenshot()}, format='multipart'))
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'roi:view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order_id, 'affected_provider_account_ids': [self.accounts[self.provider.pk].pk],
            'reason': '双方同意取消服务', 'client_request_id': 'precise-negotiation-case',
        }, format='json'))
        if complete_before_agreement:
            self.login(self.provider)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/complete/',
                                     {'completion_image': flow.screenshot()}, format='multipart'))
            order.refresh_from_db()
            self.assertIsNotNone(order.completed_at)
            original_completed_at = order.completed_at
            self.login(self.admin)
        path = f'/api/admin/aftersales/{case["id"]}/negotiation-proposal/'
        body = {'request_id': 'precise-negotiation-proposal', 'expected_version': 0,
                'refund_units': 1500, 'coin_units_per_coin': 100, 'explanation': '未完成服务全退',
                'provider_terms': [{'account_id': self.accounts[self.provider.pk].pk, 'retained_units': 0}]}
        self.assertNotEqual(self.client.post(path, {k: v for k, v in body.items() if k != 'coin_units_per_coin'},
                                             format='json').status_code, 200)
        preview = self.ok(self.client.get(path.replace('negotiation-proposal', 'negotiation-preview'),
                                          {'refund_units': 1500, 'coin_units_per_coin': 100}))
        self.assertEqual((preview['refund_units'], preview['coin_units_per_coin'],
                          preview['provider_terms'][0]['burden_units']), (1500, 100, liability))
        self.assertEqual(preview['provider_terms'][0]['original_income_units'], pending if precise_burden else 1500)
        self.assertNotEqual(self.client.post(path, {**body, 'refund_units': 1000}, format='json').status_code, 200)
        proposal = self.ok(self.client.post(path, body, format='json'))
        self.assertEqual((proposal['refund_units'], proposal['coin_units_per_coin']), (1500, 100))
        for user in (self.boss, self.provider):
            self.login(user)
            user_path = f'/api/orders/orders/{order_id}/negotiation-proposal/'
            seen = self.ok(self.client.get(user_path))
            self.assertEqual((seen['refund_units'], seen['coin_units_per_coin']), (1500, 100))
            self.ok(self.client.post(user_path, {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        execute = f'/api/admin/aftersales/{case["id"]}/negotiation-execution/'
        payload = {'proposal_id': proposal['id'], 'client_request_id': 'precise-negotiation-execution'}
        self.login(self.admin)
        if fixed_commission is not None:
            from club_accounts.models import ClubAccount
            ClubAccount.objects.filter(pk=account.pk).update(business_cycle=order.business_cycle + 1)
            stale = self.client.post(execute, payload, format='json')
            self.assertNotEqual(stale.data['code'], 0, stale.data)
            self.assertIn('老板业务周期已变化', stale.data['msg'])
            self.assertFalse(order.refund_records.exists())
            ClubAccount.objects.filter(pk=account.pk).update(business_cycle=order.business_cycle)
        if deduction:
            short = self.client.post(execute, payload, format='json')
            self.assertNotEqual(short.data['code'], 0, short.data)
            self.assertFalse(order.refund_records.exists())
            self.assertEqual(Wallet.objects.get(pk=provider_wallet.pk).balance, deduction - 1)
            Wallet.objects.filter(pk=provider_wallet.pk).update(balance=deduction)
        funding = self.ok(self.client.get(path.replace('negotiation-proposal', 'negotiation-funding'),
                                          {'refund_units': 1500, 'coin_units_per_coin': 100}))
        self.assertEqual((funding['refund_units'], funding['coin_units_per_coin'], funding['book_amounts_sufficient']),
                         (1500, 100, True))
        result = self.ok(self.client.post(execute, payload, format='json'))
        self.assertEqual((result['status'], result['refund_units'], result['coin_units_per_coin']),
                         ('COMPLETED', 1500, 100))
        execution = NegotiationExecution.objects.get(pk=result['execution_id'])
        self.assertEqual(result['customer_transaction_id'], execution.customer_transaction_id)
        order.refresh_from_db()
        buyer.refresh_from_db()
        completed_at = original_completed_at if complete_before_agreement else execution.accepted_at
        self.assertEqual((order.status, order.payment_status, order.completed_at, buyer.balance),
                         ('COMPLETED', 'REFUNDED', completed_at, 210000))
        self.assertEqual(execution.completed_by_negotiation, not complete_before_agreement)
        self.assertEqual((execution.refund.amount, execution.customer_transaction.amount,
                          execution.customer_transaction.coin_units_per_coin), (150, 1500, 100))
        share = execution.shares.get()
        self.assertEqual((share.pending_deduction, share.wallet_deduction, share.deposit_deduction),
                         (pending, deduction, 0))
        if deduction:
            self.assertEqual((share.wallet_transaction.amount, share.wallet_transaction.coin_units_per_coin), (-deduction, 100))
            provider_wallet.refresh_from_db()
            self.assertEqual((provider_wallet.balance, provider_wallet.frozen_amount), (0, 5000))
            self.assertEqual((execution.refund.recovered_amount, execution.refund.recovered_coin_units_per_coin,
                              share.coin_units_per_coin), (deduction, 100, 100))
        expected_release = None if complete_before_agreement else execution.accepted_at
        self.assertEqual(OrderWorkStint.objects.get(order=order).released_at, expected_release)
        self.assertEqual(list(order.point_allocations.values_list('amount', 'refunded_amount')), [(1500, 1500)])
        self.assertEqual(self.ok(self.client.post(execute, payload, format='json')), result)
        self.assertEqual(self.ok(self.client.get(execute, payload)), result)
        entries = [('PAY', -1500, 100), ('REFUND', 1500, 100)]
        if deduction:
            entries.append(('REFUND', -deduction, 100))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         entries)
        tx = verify_refund_wallet_event(execution.refund)
        self.assertEqual(tx.pk, execution.customer_transaction_id)
        if fixed_commission is not None:
            from rest_framework.exceptions import ValidationError
            from stores.db import transaction
            fixed_share = order.precise_settlement.shares.get()
            with transaction.atomic():
                type(fixed_share).objects.filter(pk=fixed_share.pk).update(
                    fixed_rule={**fixed_share.fixed_rule, 'configured_amount': fixed_commission - 1})
                with self.assertRaises(ValidationError):
                    verify_refund_wallet_event(execution.refund)
                period = period_revenue(order.created_at - timedelta(seconds=1), tx.created_at + timedelta(seconds=1))
                self.assertIn(order.pk, period['invalid_order_ids'])
                self.assertIsNone(period['net_units'])
                transaction.set_rollback(True)
        self.assertEqual(ordinary_negotiation_cost(order, tx.created_at, tx.created_at + timedelta(seconds=1)),
                         {'provider': -liability, 'coin_units_per_coin': 100, 'referral': 0, 'gift_compensation': 0}
                         if precise_burden else {'provider': -150, 'referral': 0, 'gift_compensation': 0})
        day = timezone.localdate(tx.created_at).isoformat()
        roi = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))['operating']
        self.assertEqual((roi['provider_cost_fen'], roi['realized_shop_income_fen'], roi['unknown_cost_order_ids']),
                         (-(deduction // 10), 0, []))
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        DefaultPaymentSource.objects.filter(pk=source.pk).update(refunded_amount=source.amount - 1)
        self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
        self.assertNotEqual(self.client.post(execute, payload, format='json').status_code, 200)
        DefaultPaymentSource.objects.filter(pk=source.pk).update(refunded_amount=source.amount)
        self.assertEqual(self.ok(self.client.get(execute, payload)), result)
        if complete_before_agreement:
            Order.objects.filter(pk=order_id).update(completed_at=original_completed_at + timedelta(microseconds=1))
            self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
            Order.objects.filter(pk=order_id).update(completed_at=original_completed_at)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        if not complete_before_agreement:
            self.login(self.provider)
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                     {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        execution.refresh_from_db()
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(execution.finalized_at, order.settled_at)
        if deduction:
            entries.append(('SHOP_INCOME', deduction, 100))
            self.assertEqual(Wallet.objects.get(pk=shop_wallet.pk).balance, deduction)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         entries)
        self.assertEqual(self.ok(self.client.get(execute, payload)), result)
        admin = self.ok(self.client.get(f'/api/admin/orders/{order_id}/'))
        self.assertEqual(admin['settlement_status'], 'SETTLED')
        self.assertEqual(admin['precise_income'], {'coin_units_per_coin': 100, 'provider_income': 0,
                                                  'shop_income': deduction})
        if precise_burden:
            self.assertEqual((admin['refund_summary']['recovered_amount'],
                              admin['refund_summary']['recovered_coin_units_per_coin']), (deduction, 100))
            self.assertEqual(admin['providers'][0]['precise_income']['posted_income'], 0)
            roi = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))['operating']
            self.assertEqual((roi['provider_cost_fen'], roi['realized_shop_income_fen']),
                             (-(deduction // 10), deduction // 10))
        self.login(self.provider)
        provider = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        self.assertEqual((provider['settlement_status'], provider['precise_income']['posted_income']), ('SETTLED', 0))
        if precise_burden:
            details = provider['refund_summary']
            self.assertEqual((details['negotiated_provider_burden'], details['recovered_amount'],
                              details['net_income'], details['income_coin_units_per_coin']), (liability, deduction, -deduction, 100))
        self.login(self.boss)
        customer = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        self.assertEqual(customer['settlement_status'], 'SETTLED')
        if precise_burden:
            self.assertEqual(customer['refund_summary']['records'][0]['wallet_credit'],
                             {'amount': 1500, 'coin_units_per_coin': 100, 'transaction_id': tx.pk})
            from stores.db import transaction
            from wallet.models import SettlementClockEvidence
            self.login(self.admin)
            for posting_id in filter(None, (share.wallet_transaction_id, execution.shop_transaction_id)):
                with transaction.atomic():
                    Transaction.objects.filter(pk=posting_id).update(created_at=order.created_at)
                    self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
                    transaction.set_rollback(True)
            for subject, operation in (('PRECISE_REFUND', 'FINALIZE'), ('SUBMISSION', 'REVIEW')):
                with transaction.atomic():
                    edited = SettlementClockEvidence.objects.filter(
                        order=order, subject_type=subject, operation=operation).update(clock_evidence={})
                    self.assertEqual(edited, 1)
                    self.assertNotEqual(self.client.get(execute, payload).status_code, 200)
                    details = self.ok(self.client.get(f'/api/admin/orders/{order_id}/'))
                    self.assertEqual(details['settlement_status'], 'REVIEW')
                    self.assertIsNone(details['refund_summary']['recovered_amount'])
                    self.assertEqual(order.transactions.count(), len(entries))
                    transaction.set_rollback(True)

    def _buy_precise_mixed_service(self, *, pure_principal=False, fixed_commission=None, signed_discount=False,
                                   verify_compensation_source=False):
        from engagement.models import PointFundingLot
        from engagement.services import config
        from wallet.models import get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        signed_mixed = signed_discount and not pure_principal
        self.service.price = 550 if signed_discount else 300
        self.service.commission_rate = 17 if signed_mixed else 7
        if fixed_commission is not None:
            self.service.commission_type = 'FIXED'
            self.service.commission_override = True
            self.service.commission_fixed = fixed_commission
        self.service.save(update_fields=['price', 'commission_rate', 'commission_type',
                                         'commission_override', 'commission_fixed'])
        operation = config()
        operation.vip_enabled, operation.points_enabled, operation.base_points_rate = True, True, 100
        operation.save(update_fields=['vip_enabled', 'points_enabled', 'base_points_rate'])
        account = self.accounts[self.boss.pk]
        buyer = get_wallet(account=account, user=self.boss)
        original_balance = 6200 if signed_discount else 4000 if pure_principal else 3100
        Wallet.objects.filter(pk=buyer.pk).update(
            coin_units_per_coin=100, balance=0 if verify_compensation_source else original_balance)
        if signed_mixed:
            lots = [('tail', 'PREPAID', 1), ('principal', 'PREPAID', 5499), ('gift', 'GIFT', 400),
                    ('compensation', 'COMPENSATION', 300)]
        elif pure_principal:
            lots = [('tail', 'PREPAID', 1), ('principal', 'PREPAID', original_balance - 1)]
        else:
            lots = [('tail', 'PREPAID', 1), ('principal', 'PREPAID', 2799)]
            lots.extend([('gift', 'GIFT', 200), ('compensation', 'COMPENSATION', 100)])
        if verify_compensation_source:
            compensation = self._post_checkout_funding(buyer, lots)
        else:
            compensation = None
            for source, kind, amount in lots:
                PointFundingLot.objects.create(account=account, source_key=f'mixed-precise-{source}',
                                               kind=kind, remaining=amount, coin_units_per_coin=100)
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'CASH', profile.effective_deposit_required
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        provider = get_wallet(account=profile.account, user=self.provider)
        shop = get_platform_wallet()
        wallets = Wallet.objects.filter(pk__in=(provider.pk, shop.pk))
        if signed_discount:
            from django.db.models import F
            wallets.update(coin_units_per_coin=100, balance=F('balance') * 10)
        else:
            wallets.update(coin_units_per_coin=100)
        self.login(self.boss)
        payload = {'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
                   'support_contact_id': self.card.pk, 'coin_units_per_coin': 100,
                   'gift_balance_amount': 0 if pure_principal else 100,
                   'compensation_balance_amount': 0 if pure_principal else 100}
        if signed_discount:
            from coupons.models import Coupon, UserCoupon
            from orders.tests.factories import make_promotion

            template = Coupon.objects.create(name='隔离满53减1', discount_type='THRESHOLD', threshold=530, amount=10)
            coupon = UserCoupon.objects.create(account=account, coupon=template)
            promotion = make_promotion(discount_rate=95)
            options = self.ok(self.client.post('/api/orders/discount-options-preview/',
                {'service_id': self.service.pk}, format='json'))['options']
            option = next(item for item in options if (item['coupon_id'], item['promotion_id']) == (coupon.pk, promotion.pk))
            payload.update(discount_selection_token=option['selection_token'], expected_amount=5200,
                           client_request_id='precise-discount-negotiation-payment')
            if signed_mixed:
                payload.update(gift_balance_amount=300, compensation_balance_amount=200)
                quote = self.ok(self.client.post('/api/orders/quote/', payload, format='json'))
                self.assertEqual((quote['amount'], quote['coin_units_per_coin'], quote['balance_sufficient']),
                                 (5200, 100, True))
                shortfall = {**payload, 'gift_balance_amount': 400, 'compensation_balance_amount': 300}
                blocked_quote = self.ok(self.client.post('/api/orders/quote/', shortfall, format='json'))
                self.assertFalse(blocked_quote['balance_sufficient'])
                self.assertIn('本金不足', blocked_quote['funding_error'])
                rejected = self.client.post('/api/orders/create/', shortfall, format='json')
                self.assertEqual((rejected.status_code, rejected.data['errorCode']), (409, 'WALLET_PAYMENT_UNAVAILABLE'))
                self.assertFalse(Order.objects.exists())
                coupon.refresh_from_db()
                self.assertEqual((coupon.status, coupon.order_id), ('UNUSED', None))
                buyer.refresh_from_db()
                self.assertEqual(buyer.balance, 6200)
            result = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
            return Order.objects.get(pk=result['id']), buyer, provider, shop
        if compensation:
            self._assert_compensation_rejected_as_principal(buyer, compensation, payload)
        quote = self.ok(self.client.post('/api/orders/quote/', payload, format='json'))
        self.assertEqual((quote['amount'], quote['coin_units_per_coin'], quote['balance_sufficient']), (3000, 100, True))
        payload.update(client_request_id='precise-selected-mixed-principal', expected_amount=3000)
        if not pure_principal:
            rejected = self.client.post('/api/orders/create/', {**payload, 'gift_balance_amount': 200}, format='json')
            self.assertEqual((rejected.status_code, rejected.data['errorCode']), (409, 'WALLET_PAYMENT_UNAVAILABLE'))
            self.assertFalse(Order.objects.exists())
        type(profile).objects.filter(pk=profile.pk).update(deposit_mode='EARNINGS')
        rejected = self.client.post('/api/orders/create/', payload, format='json')
        self.assertNotEqual(rejected.data['code'], 0, rejected.data)
        self.assertFalse(Order.objects.exists())
        type(profile).objects.filter(pk=profile.pk).update(deposit_mode='CASH')
        result = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
        order = Order.objects.get(pk=result['id'])
        allocations = [('PREPAID', 1), ('PREPAID', 2999)] if pure_principal else [
            ('PREPAID', 1), ('PREPAID', 2799), ('GIFT', 100), ('COMPENSATION', 100)]
        self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('kind', 'amount')), allocations)
        if compensation:
            self.assertEqual(order.funding_allocations.get(kind='COMPENSATION').lot_id, compensation.pk)
        self.assertEqual(result['payment']['amount'], 3000)
        self.assertEqual(result['payment']['coin_units_per_coin'], 100)
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, 1000 if pure_principal else 100)
        repeated = self.client.post('/api/orders/create/', payload, format='json')
        self.assertEqual(repeated.data['fundResult']['data'], result)
        return order, buyer, provider, shop

    def _post_checkout_funding(self, buyer, lots):
        from django.urls import reverse
        from console.models import AdminAuditLog
        from engagement.models import PointFundingLot
        from wallet.adjustment_receipts import SCOPE, adjustment_fingerprint
        from wallet.models import IdempotencyKey

        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'wallet:adjust']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        route_id = f'00{buyer.pk}'
        url = reverse('admin-wallet-adjust', kwargs={'pk': route_id})
        for source, kind, amount in lots:
            request_id, remark = f'original-checkout-{source}', '隔离普通单原资金'
            raw_request_id = f'  {request_id}  '
            result = self.ok(self.client.post(url, {
                'amount': amount, 'coin_units_per_coin': 100, 'balance_kind': kind,
                'remark': remark, 'client_request_id': raw_request_id,
            }, format='json'))
            tx = Transaction.objects.get(pk=result['transaction_id'], wallet=buyer)
            lot = PointFundingLot.objects.get(account_id=buyer.account_id, source_key=f'wallet-adjust:{tx.pk}')
            self.assertEqual((tx.tx_type, tx.amount, tx.coin_units_per_coin, tx.status), ('ADJUST', amount, 100, 'SUCCESS'))
            self.assertEqual((lot.kind, lot.remaining, lot.coin_units_per_coin), (kind, amount, 100))
            receipt = IdempotencyKey.objects.get(scope=SCOPE, request_id=request_id, account=tx.operator_account)
            self.assertEqual(receipt.request_fingerprint, adjustment_fingerprint(route_id, amount, kind, remark, 100))
            self.assertEqual(receipt.response['transaction_id'], tx.pk)
            self.assertTrue(AdminAuditLog.objects.filter(path=url, method='POST', status_code=200,
                operator_account=tx.operator_account, request_body__client_request_id=raw_request_id).exists())
            if kind == 'COMPENSATION':
                compensation = lot
        return compensation

    def _assert_compensation_rejected_as_principal(self, buyer, lot, payload):
        from console.models import AdminAuditLog
        from engagement.models import PointFundingLot
        from stores.db import transaction
        from wallet.models import IdempotencyKey

        quote_url, pay_url = '/api/orders/quote/', '/api/orders/create/'
        with transaction.atomic():
            self.service.price = 280
            self.service.save(update_fields=['price'])
            principal = {**payload, 'expected_amount': 2800, 'client_request_id': 'verified-original-principal',
                         'gift_balance_amount': 0, 'compensation_balance_amount': 0}
            with transaction.atomic():
                duplicate = AdminAuditLog.objects.get(operator_account=self.accounts[self.admin.pk],
                    resource='wallets', method='POST', status_code=200,
                    request_body__client_request_id='  original-checkout-tail  ')
                duplicate.pk = None
                duplicate.request_body = {**duplicate.request_body, 'client_request_id': ' original-checkout-tail \t'}
                duplicate.save(force_insert=True)
                for url in (quote_url, pay_url):
                    unavailable = self.client.post(url, principal, format='json')
                    self.assertEqual(unavailable.status_code, 400, unavailable.data)
                    self.assertIn('原调账无法核实为本金', str(unavailable.data))
                self.assertFalse(Transaction.objects.filter(wallet=buyer, tx_type='PAY').exists())
                self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 3100)
                transaction.set_rollback(True)
            quote = self.ok(self.client.post(quote_url, principal, format='json'))
            self.assertEqual((quote['balance_sufficient'], quote['prepaid_balance']), (True, 2800))
            paid = self.ok(self.client.post(pay_url, principal, format='json'))
            order = Order.objects.get(pk=paid['id'])
            self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('kind', 'amount')),
                             [('PREPAID', 1), ('PREPAID', 2799)])
            self.assertEqual(PointFundingLot.objects.get(pk=lot.pk).remaining, 100)
            transaction.set_rollback(True)
        for price, gift in ((290, 0), (300, 100)):
            with self.subTest(gift=gift), transaction.atomic():
                self.service.price = price
                self.service.save(update_fields=['price'])
                request = {**payload, 'expected_amount': price * 10, 'client_request_id': f'compensation-as-principal-{gift}',
                           'gift_balance_amount': gift, 'compensation_balance_amount': 0}
                quote = self.ok(self.client.post(quote_url, request, format='json'))
                self.assertEqual((quote['balance_sufficient'], quote['prepaid_balance'], quote['compensation_balance']),
                                 (False, 2800, 100))
                PointFundingLot.objects.filter(pk=lot.pk).update(kind='PREPAID')
                rejected_quote = self.client.post(quote_url, request, format='json')
                rejected_pay = self.client.post(pay_url, request, format='json')
                for rejected in (rejected_quote, rejected_pay):
                    self.assertEqual(rejected.status_code, 400, rejected.data)
                    self.assertIn('原调账无法核实为本金', str(rejected.data))
                self.assertFalse(Order.objects.filter(customer_account_id=buyer.account_id).exists())
                self.assertFalse(Transaction.objects.filter(wallet=buyer, tx_type='PAY').exists())
                self.assertFalse(IdempotencyKey.objects.filter(account_id=buyer.account_id,
                    request_id=request['client_request_id']).exists())
                self.assertEqual(PointFundingLot.objects.get(pk=lot.pk).remaining, 100)
                self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 3100)
                transaction.set_rollback(True)
        self.service.refresh_from_db()

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_signed_mixed_discount_settles_from_original_principal_and_accrues_on_original_price(self):
        from engagement.models import PointLedger
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, buyer, provider, shop = self._buy_precise_mixed_service(signed_discount=True)
        rows = order.funding_allocations.order_by('pk')
        self.assertEqual(list(rows.values_list('kind', 'amount')),
                         [('PREPAID', 1), ('PREPAID', 4699), ('GIFT', 300), ('COMPENSATION', 200)])
        self.finish(order)
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        for wallet in (buyer, provider, shop):
            wallet.refresh_from_db()
        self.assertEqual((buyer.balance, provider.balance, shop.balance), (1000, 4565, 135))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -5200, 100), ('INCOME', 4565, 100), ('SHOP_INCOME', 135, 100)])
        self.assertEqual(PointLedger.objects.get(event_key=f'order:{order.pk}:points').amount, 470)
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], 55)
        with transaction.atomic():
            rows.filter(kind='GIFT').update(refunded_amount=1)
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            transaction.set_rollback(True)

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_signed_mixed_discount_full_prestart_refund_restores_every_lot_and_coupon(self):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from coupons.models import UserCoupon
        from engagement.models import PointLedger
        from orders.legacy_funding_refunds import PRECISE_EVIDENCE_KEY
        from rest_framework.exceptions import ValidationError
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, buyer, provider, shop = self._buy_precise_mixed_service(signed_discount=True)
        coupon = order.used_coupons.get()
        self.login(self.admin)
        path = f'/api/admin/orders/{order.pk}'
        preview = self.ok(self.client.get(f'{path}/refund-preview/'))
        self.assertEqual((preview['wallet_credit_amount'], preview['wallet_coin_units_per_coin']), (5200, 100))
        payload = {'reason': '隔离混合优惠全退', 'plan_token': preview['plan_token'],
                   'client_request_id': 'precise-mixed-discount-full-refund'}
        initial = self.ok(self.client.post(f'{path}/refund/', payload, format='json'))
        replay = self.ok(self.client.post(f'{path}/refund/', payload, format='json'))
        self.assertEqual(initial['refund_summary'], replay['refund_summary'])
        self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('refunded_amount', 'lot__remaining')),
                         [(1, 1), (4699, 5499), (300, 400), (200, 300)])
        for wallet in (buyer, provider, shop):
            wallet.refresh_from_db()
        self.assertEqual((buyer.balance, provider.balance, shop.balance), (6200, 0, 0))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -5200, 100), ('REFUND', 5200, 100)])
        coupon.refresh_from_db()
        self.assertEqual((coupon.order_id, coupon.status), (None, UserCoupon.Status.UNUSED))
        self.assertFalse(PointLedger.objects.filter(order=order).exists())
        fee = self._platform_service_fee_detail(order)
        self.assertEqual((fee['status'], fee['fee_coin_hundredths']), ('NOT_DUE', 0))
        order.refresh_from_db()
        refund = order.refund_records.get()
        credit = verify_refund_wallet_event(refund)
        self.assertEqual(credit.pk, refund.customer_transaction_id)
        effects = refund.benefit_effects
        for corrupt in ({**effects, 'order_coupon_results': []},
                        {key: value for key, value in effects.items() if key != PRECISE_EVIDENCE_KEY}):
            with transaction.atomic():
                type(refund).objects.filter(pk=refund.pk).update(benefit_effects=corrupt)
                refund.refresh_from_db()
                with self.assertRaises(ValidationError):
                    verify_refund_wallet_event(refund)
                period = period_revenue(credit.created_at, credit.created_at + timedelta(seconds=1))
                self.assertIn(order.pk, period['invalid_order_ids'])
                self.login(self.boss)
                record = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['refund_summary']['records'][0]
                self.assertIsNone(record['wallet_credit'])
                self.assertIsNone(record['coupon_results'])
                transaction.set_rollback(True)

    @override_settings(**DISCOUNT_SETTLEMENT_SETTINGS)
    def test_signed_mixed_discount_first_negotiation_refunds_only_original_principal(self):
        self.exercise_precise_discount_refund(selected=True, mixed=True)

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_precise_signed_discount_partial_refund_preserves_coupon_and_original_fee_basis(self):
        self.exercise_precise_discount_refund()

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_precise_signed_discount_full_refund_restores_coupon_and_records_zero_fee(self):
        self.exercise_precise_discount_refund(full=True)

    @override_settings(**DISCOUNT_SETTLEMENT_SETTINGS)
    def test_precise_signed_discount_partial_selected_principal_refund(self):
        self.exercise_precise_discount_refund(selected=True)

    @override_settings(**DISCOUNT_SETTLEMENT_SETTINGS)
    def test_precise_signed_discount_full_selected_principal_refund(self):
        self.exercise_precise_discount_refund(selected=True, full=True)

    @override_settings(**DISCOUNT_SETTLEMENT_SETTINGS)
    def test_precise_signed_discount_full_mixed_refund_restores_all_original_sources(self):
        self.exercise_precise_discount_refund(selected=True, full=True, mixed=True)

    @override_settings(**DISCOUNT_SETTLEMENT_SETTINGS, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_precise_signed_discount_full_mixed_refund_uses_verified_cash_deposit(self):
        self.exercise_precise_discount_refund(selected=True, full=True, cash=True, mixed=True)

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_precise_signed_discount_full_default_refund_uses_verified_cash_deposit(self):
        self.exercise_precise_discount_refund(full=True, cash=True)

    @override_settings(**DISCOUNT_SETTLEMENT_SETTINGS, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_precise_signed_discount_full_selected_refund_uses_verified_cash_deposit(self):
        self.exercise_precise_discount_refund(selected=True, full=True, cash=True)

    def exercise_precise_discount_refund(self, *, selected=False, full=False, cash=False, mixed=False):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from coupons.models import UserCoupon
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'roi:view', 'wallet:adjust', 'escort:deposit_topup']
        role.save(update_fields=['permissions'])
        profile = self.provider.escort_profile
        if cash:
            profile.deposit_mode, profile.deposit_paid = 'CASH', 0
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            self.login(self.admin)
            self.ok(self.client.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                'amount': profile.effective_deposit_required, 'reason': '隔离测试线下押金', 'reference': 'DISCOUNT-FULL-DEP',
                'client_request_id': 'discount-full-deposit-receipt',
            }, format='json'))
        order, buyer, provider_wallet, _ = self._buy_precise_mixed_service(pure_principal=not mixed, signed_discount=True)
        self.assertEqual(order.funding_terms is not None, selected)
        coupon = order.used_coupons.get()
        path = f'/api/orders/orders/{order.pk}/'
        self.login(self.provider)
        self.ok(self.client.post(path + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        provider_id = self.accounts[self.provider.pk].pk
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [provider_id],
            'reason': '优惠主单原支付退款', 'client_request_id': 'case-signed-discount',
        }, format='json'))
        case_path = f'/api/admin/aftersales/{case["id"]}/'
        refund_amount = 5200 if full else 500
        original_provider_income = 4565 if mixed else 5115
        shop_income = 635 if mixed and full else 135 if mixed else 85
        retained = 0 if full else original_provider_income - refund_amount
        query = {'refund_units': refund_amount, 'coin_units_per_coin': 100}
        preview = self.ok(self.client.get(case_path + 'negotiation-preview/', query))
        self.assertEqual((preview['provider_terms'][0]['original_income_units'],
                          preview['provider_terms'][0]['retained_units']), (original_provider_income, retained))
        proposal = self.ok(self.client.post(case_path + 'negotiation-proposal/', {
            **query, 'request_id': 'propose-signed-discount', 'expected_version': 0, 'explanation': '按实退店币承担',
            'provider_terms': [{'account_id': provider_id, 'retained_units': retained}],
        }, format='json'))
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(path + 'negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        execution_path = case_path + 'negotiation-execution/'
        body = {'proposal_id': proposal['id'], 'client_request_id': 'execute-signed-discount'}
        burden_after_pending = refund_amount - original_provider_income
        available = 34 if cash else burden_after_pending
        if full:
            if not cash:
                self.assertNotEqual(self.client.post(execution_path, body, format='json').data['code'], 0)
                self.assertFalse(order.refund_records.exists())
            self.ok(self.client.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
                'amount': available, 'coin_units_per_coin': 100, 'remark': '隔离测试原可用钱包',
                'client_request_id': 'discount-full-provider-wallet',
            }, format='json'))
            funding = self.ok(self.client.get(case_path + 'negotiation-funding/', query))['providers'][0]
            self.assertEqual((funding['pending_income_units'], funding['wallet_units'], funding['deposit_units'],
                              funding['shortfall_units']), (original_provider_income, available,
                                                            burden_after_pending - available, 0))
        with transaction.atomic():
            UserCoupon.objects.filter(pk=coupon.pk).update(order=None)
            self.assertNotEqual(self.client.post(execution_path, body, format='json').data['code'], 0)
            self.assertFalse(order.refund_records.exists())
            transaction.set_rollback(True)
        if cash and mixed:
            original_deposit = profile.cash_deposit_topups.get().platform_transaction
            with transaction.atomic():
                Transaction.objects.filter(pk=original_deposit.pk).update(balance_after=original_deposit.balance_after + 1)
                self.assertNotEqual(self.client.post(execution_path, body, format='json').data['code'], 0)
                self.assertFalse(order.refund_records.exists())
                self.assertFalse(order.funding_allocations.filter(refunded_amount__gt=0).exists())
                self.assertEqual(Wallet.objects.get(pk=provider_wallet.pk).balance, available)
                transaction.set_rollback(True)
        reply = self.ok(self.client.post(execution_path, body, format='json'))
        self.assertEqual(self.ok(self.client.post(execution_path, body, format='json')), reply)
        order.refresh_from_db()
        refund = order.refund_records.get()
        self.assertEqual((refund.customer_transaction.amount, verify_refund_wallet_event(refund).pk),
                         (refund_amount, refund.customer_transaction_id))
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, 1000 + refund_amount)
        sources = order.funding_allocations.order_by('pk') if selected else order.default_points_snapshot.sources.order_by('pk')
        if mixed and full:
            expected_sources = [(1, 1), (4699, 4699), (300, 300), (200, 200)]
        elif mixed:
            expected_sources = [(1, 1), (4699, refund_amount - 1), (300, 0), (200, 0)]
        else:
            expected_sources = [(1, 1), (5199, refund_amount - 1)]
        self.assertEqual(list(sources.values_list('amount', 'refunded_amount')), expected_sources)
        coupon.refresh_from_db()
        self.assertEqual((coupon.status, coupon.order_id), (UserCoupon.Status.UNUSED, None) if full
                         else (UserCoupon.Status.USED, order.pk))
        self.login(self.provider)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        if mixed and full:
            from django.db import DatabaseError
            from engagement.license_refund_vip_review import record_locked

            def record_during_outage(*args, **kwargs):
                with patch('stores.license_snapshot.business_status', side_effect=DatabaseError('isolated VIP outage')):
                    return record_locked(*args, **kwargs)

            with (override_settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True),
                  patch('engagement.license_refund_vip_review.record_locked', side_effect=record_during_outage)):
                confirm_due_consumption()
        else:
            confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.funding_benefits_resolved_at)
        expected_provider = [('REFUND', -available, 100)] if full else [('INCOME', retained, 100)]
        if cash:
            cash_debit = burden_after_pending - available
            expected_provider.append(('DEPOSIT_INCOME', -cash_debit, 100))
            deficit = refund.deposit_deficits.get()
            self.assertEqual((deficit.amount, deficit.coin_units_per_coin), (cash_debit, 100))
            profile.refresh_from_db()
            self.assertEqual(profile.deposit_paid_hundredths, profile.effective_deposit_required * 10 - cash_debit)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -5200, 100), ('REFUND', refund_amount, 100), *expected_provider,
                          ('SHOP_INCOME', shop_income, 100)])
        if cash and mixed:
            self.verify_precise_mixed_refund_cash_topup(profile, deficit, refund)
        if mixed:
            from console.roi_period import ordinary_negotiation_cost
            from engagement.models import PointLedger

            points = PointLedger.objects.filter(event_key=f'order:{order.pk}:points')
            if full:
                self.assertFalse(points.exists())
            else:
                self.assertEqual(points.get().amount, 420)
            paid_at = order.precise_settlement.payment.created_at
            credit_at = refund.customer_transaction.created_at
            payment_cost = ordinary_negotiation_cost(order, paid_at, credit_at)
            self.assertEqual((payment_cost['provider'], payment_cost['gift_compensation']), (4565, 50))
            if full:
                refund_cost = ordinary_negotiation_cost(order, credit_at, credit_at + timedelta(seconds=1))
                self.assertEqual((refund_cost['provider'], refund_cost['gift_compensation']), (-5200, -50))
                self.verify_precise_mixed_refund_vip_review(order)
        fee = order.platform_service_fees.get()
        fee_amount = 0 if full else 50
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths, fee.fee_coin_hundredths, fee.status),
                         (5500, 0 if full else 5000, fee_amount, 'NOT_DUE' if full else 'ACCRUED'))
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], fee_amount)
        self.assertEqual(self.ok(self.client.get(execution_path, body)), reply)
        self.login(self.boss)
        customer_result = self.ok(self.client.get(path))['refund_summary']['records'][0]
        self.assertEqual(customer_result['coupon_results'][0]['outcome'], 'RETURNED' if full else 'NOT_RETURNED')
        self.login(self.admin)
        returned_at = refund.customer_transaction.created_at
        end = returned_at + timedelta(seconds=1)
        self.assertEqual(period_revenue(returned_at, end)['refunded_units'], refund_amount // 10)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True), patch(
                'orders.referral_refund_lifecycle.admit_wallet_write') as admit:
            self.assertEqual(self.ok(self.client.post(execution_path, body, format='json')), reply)
            admit.assert_not_called()
            if mixed:
                from orders.models import NegotiationProposal

                with transaction.atomic():
                    original = NegotiationProposal.objects.get(pk=proposal['id'])
                    NegotiationProposal.objects.filter(pk=original.pk).update(
                        precise_basis={**original.precise_basis, 'selected_principal': [2]})
                    unavailable = self.client.post(execution_path, body, format='json')
                    self.assertEqual(unavailable.status_code, 400, unavailable.data)
                    admit.assert_not_called()
                    transaction.set_rollback(True)
        with transaction.atomic():
            plan = order.precise_settlement
            type(plan).objects.filter(pk=plan.pk).update(discount_terms=None)
            self.assertNotEqual(self.client.get(execution_path, body).data['code'], 0)
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            self.assertIn(order.pk, period_revenue(returned_at, end)['invalid_order_ids'])
            transaction.set_rollback(True)
        with transaction.atomic():
            order.transactions.filter(tx_type='PAY').update(created_at=returned_at + timedelta(microseconds=1))
            self.assertNotEqual(self.client.get(execution_path, body).data['code'], 0)
            self.assertIn(order.pk, period_revenue(returned_at, end)['invalid_order_ids'])
            transaction.set_rollback(True)
        with transaction.atomic():
            original = refund.benefit_effects
            fake_result = {**original['order_coupon_results'][0], 'outcome': 'NOT_RETURNED' if full else 'RETURNED'}
            type(refund).objects.filter(pk=refund.pk).update(
                benefit_effects={**original, 'order_coupon_results': [fake_result]})
            self.login(self.boss)
            customer_result = self.ok(self.client.get(path))['refund_summary']['records'][0]
            self.assertIsNone(customer_result['coupon_results'])
            self.assertIsNone(customer_result['wallet_credit'])
            transaction.set_rollback(True)

    def verify_precise_mixed_refund_cash_topup(self, profile, deficit, refund):
        from orders.tests.factories import make_service, make_service_category
        from stores.db import transaction
        from wallet.models import RefundDepositIncomeApplication
        from wallet.refund_deposit import cash_repayment_hundredths

        topup_path = f'/api/admin/escorts/{profile.pk}/deposit-topups/'
        self.assertEqual((deficit.source_store_transaction.amount, deficit.source_store_transaction.deposit_owner_id),
                         (-601, profile.account_id))
        self.login(self.admin)
        body = {'amount': 60, 'reference': 'MIXED-FULL-DEP-SUPPLEMENT', 'reason': '隔离测试补退单押金',
                'client_request_id': 'mixed-discount-full-deposit-supplement'}
        with transaction.atomic():
            refund.order.funding_allocations.filter(kind='GIFT').update(refunded_amount=299)
            rejected = self.client.post(topup_path, body, format='json')
            self.assertEqual(rejected.status_code, 409, rejected.data)
            self.assertFalse(profile.cash_deposit_topups.filter(client_request_id=body['client_request_id']).exists())
            transaction.set_rollback(True)
        with transaction.atomic():
            execution = refund.negotiation_execution
            after_resolution = execution.termination_processed_at + timedelta(microseconds=1)
            self.assertLess(after_resolution, execution.shares.get().settled_at)
            type(deficit).objects.filter(pk=deficit.pk).update(created_at=after_resolution)
            rejected = self.client.post(topup_path, body, format='json')
            self.assertEqual(rejected.status_code, 409, rejected.data)
            self.assertFalse(profile.cash_deposit_topups.filter(client_request_id=body['client_request_id']).exists())
            transaction.set_rollback(True)
        with transaction.atomic():
            debit = refund.negotiation_execution.shares.get().wallet_transaction
            Transaction.objects.filter(pk=debit.pk).update(amount=debit.amount + 1)
            rejected = self.client.post(topup_path, body, format='json')
            self.assertEqual(rejected.status_code, 409, rejected.data)
            self.assertFalse(profile.cash_deposit_topups.filter(client_request_id=body['client_request_id']).exists())
            transaction.set_rollback(True)
        result = self.ok(self.client.post(topup_path, body, format='json'))
        self.assertEqual(self.ok(self.client.post(topup_path, body, format='json')), result)
        topup = profile.cash_deposit_topups.get(client_request_id=body['client_request_id'])
        repayment = deficit.cash_repayments.get()
        deficit.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual((topup.platform_transaction.amount, repayment.topup_id, cash_repayment_hundredths(repayment),
                          deficit.remaining_hundredths, profile.deposit_paid_hundredths),
                         (600, topup.pk, 600, 1, profile.effective_deposit_required * 10 - 1))
        extra = self.client.post(topup_path, {**body, 'amount': 1, 'reference': 'MIXED-FULL-DEP-EXCESS',
                                 'client_request_id': 'mixed-discount-full-deposit-excess'}, format='json')
        self.assertEqual(extra.status_code, 400, extra.data)
        self.assertEqual(refund.deposit_deficits.count(), 1)
        gift = make_service(name='隔离补差礼物', price=10, service_category=make_service_category(is_gift=True))
        self.login(self.boss)
        path = '/api/orders/gifts/send/'
        payload = {'gift_service_id': gift.pk, 'provider_id': profile.account_id, 'quantity': 1,
                   'expected_amount': 100, 'coin_units_per_coin': 100, 'client_request_id': 'mixed-cash-gap-gift'}
        sent = self.ok(self.client.post(path, payload, format='json'))
        gift_order = Order.objects.get(pk=sent['id'])
        income = gift_order.transactions.get(tx_type='GIFT', wallet__account_id=profile.account_id)
        application = RefundDepositIncomeApplication.objects.get(source_transaction=income)
        final_repayment = deficit.repayments.get(application=application)
        deficit.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual((income.amount, application.applied_amount, final_repayment.provider_transaction.amount,
                          final_repayment.store_transaction.amount, deficit.remaining_hundredths,
                          income.wallet.balance, profile.deposit_paid_hundredths),
                         (100, 1, -1, 1, 0, 99, profile.effective_deposit_required * 10))
        self.assertIsNotNone(deficit.closed_at)
        replay = self.client.post(path, payload, format='json')
        self.assertEqual(replay.data['fundResult']['data'], sent)
        self.assertEqual(deficit.repayments.count(), 1)

    def verify_precise_mixed_refund_vip_review(self, order):
        from uuid import uuid4
        from rest_framework.exceptions import ValidationError
        from engagement.license_refund_vip_review import resolve_locked
        from engagement.models import LicenseRefundVipDecision, LicenseRefundVipReview
        from stores.context import store_context
        from stores.db import transaction
        from stores.models import PlatformAccount

        decision = LicenseRefundVipDecision.objects.get(order=order)
        self.assertEqual((decision.outcome, decision.paid_units, decision.refunded_units,
                          order.funding_award_refunded_principal), ('UNKNOWN', 520, 520, 4700))
        self.assertEqual(decision.license_evidence['status'], 'CONTROL_UNAVAILABLE')
        actor = PlatformAccount.objects.get(username=f'service-fee-owner-{self.store.slug}')
        check = {'request_id': uuid4(), 'actor_id': actor.pk, 'outcome': 'ALLOW', 'reason': '核对原逐批返款'}
        before = list(order.transactions.order_by('pk').values())
        with store_context(self.store), transaction.atomic():
            with transaction.atomic():
                order.funding_allocations.filter(kind='GIFT').update(refunded_amount=299)
                with self.assertRaises(ValidationError):
                    resolve_locked(decision.pk, **check)
                self.assertFalse(LicenseRefundVipReview.objects.filter(decision=decision).exists())
                transaction.set_rollback(True)
            reviewed = resolve_locked(decision.pk, **check)
            self.assertEqual(resolve_locked(decision.pk, **check).pk, reviewed.pk)
        self.assertEqual((reviewed.vip_applied, reviewed.vip_recalculation_pending), (False, False))
        self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
        self.assertEqual(list(order.transactions.order_by('pk').values()), before)

    @override_settings(**PLATFORM_FUNDING_SETTINGS)
    def test_precise_selected_principal_partial_refund_preserves_sources_and_awards_net_points(self):
        self.exercise_selected_principal_refund()

    @override_settings(**PLATFORM_FUNDING_SETTINGS)
    def test_precise_selected_principal_fixed_full_refund_preserves_original_shop_income(self):
        self.exercise_selected_principal_refund(fixed_commission=73)

    @override_settings(**PLATFORM_FUNDING_SETTINGS, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_negotiated_main_refund_before_settlement_accrues_on_the_cash_net(self):
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order = self.exercise_selected_principal_refund()
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.payment_id, fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths, fee.status),
                         (order.precise_settlement.payment_id, 3000, 2500, 25, 'ACCRUED'))
        self.assertFalse(fee.reversals.exists())
        detail = self._platform_service_fee_detail(order)
        self.assertEqual((detail['fee_coin_hundredths'], detail['status']), (25, 'ACCRUED'))
        with transaction.atomic():
            credit = order.refund_records.get().customer_transaction
            Transaction.objects.filter(pk=credit.pk).update(balance_after=credit.balance_after + 1)
            unreadable = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            self.assertEqual((unreadable['fee_coin_hundredths'], unreadable['status']), (None, 'REVIEW'))
            transaction.set_rollback(True)
        with transaction.atomic():
            order.platform_service_fees.update(fee_coin_hundredths=26)
            unreadable = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            self.assertEqual((unreadable['fee_coin_hundredths'], unreadable['status']), (None, 'REVIEW'))
            transaction.set_rollback(True)

    @override_settings(**PLATFORM_FUNDING_SETTINGS, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_negotiated_main_full_refund_has_no_fee_on_provider_compensation(self):
        self.authorize_platform_service_fee_store()
        order = self.exercise_selected_principal_refund(fixed_commission=73)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths, fee.status), (3000, 0, 0, 'NOT_DUE'))
        self.assertFalse(fee.reversals.exists())
        detail = self._platform_service_fee_detail(order)
        self.assertEqual((detail['fee_coin_hundredths'], detail['status']), (0, 'NOT_DUE'))

    @override_settings(**PLATFORM_FUNDING_SETTINGS, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_negotiated_mixed_main_fee_uses_original_price_less_actual_refund(self):
        self.authorize_platform_service_fee_store()
        order = self.exercise_selected_principal_refund(mixed=True)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths, fee.status), (3000, 2500, 25, 'ACCRUED'))
        self.assertFalse(fee.reversals.exists())
        detail = self._platform_service_fee_detail(order)
        self.assertEqual((detail['fee_coin_hundredths'], detail['status']), (25, 'ACCRUED'))

    @override_settings(**PLATFORM_FUNDING_SETTINGS)
    def test_precise_selected_mixed_payment_partial_refund_retains_original_nonprincipal_sources(self):
        self.exercise_selected_principal_refund(mixed=True, verify_compensation_source=True)

    @override_settings(**PLATFORM_FUNDING_SETTINGS, WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_legacy_signed_partial_refund_posts_in_hundredths_after_wallet_cutover(self):
        self.exercise_legacy_partial_refund_after_cutover()

    @override_settings(**PLATFORM_FUNDING_SETTINGS, WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_legacy_payment_new_proposal_accepts_the_switched_api_amounts(self):
        self.exercise_legacy_partial_refund_after_cutover(propose_after_cutover=True)

    @override_settings(**PLATFORM_FUNDING_SETTINGS)
    def test_legacy_partial_refund_rechecks_current_staff_on_receipt(self):
        from console.models import AdminAuditLog
        from orders import negotiation_termination

        order, payment, url, payload, receipt = self.completed_legacy_partial_refund()
        role = self.admin.admin_membership.roles.first()
        rows = type(role).objects.filter(pk=role.pk)
        limited = [permission for permission in role.permissions if permission != 'order:refund']
        verify = negotiation_termination.verify_termination_evidence

        def verify_then_revoke(execution):
            verify(execution)
            rows.update(permissions=limited)

        for send, options in ((self.client.get, {}), (self.client.post, {'format': 'json'})):
            with self.subTest(method=send.__name__):
                rows.update(permissions=limited)
                self.assertEqual(send(url, payload, **options).status_code, 403)
                rows.update(permissions=role.permissions)
                try:
                    with patch.object(negotiation_termination, 'verify_termination_evidence', verify_then_revoke):
                        response = send(url, payload, **options)
                    self.assertEqual(response.status_code, 403, response.data)
                finally:
                    rows.update(permissions=role.permissions)
                self.assertEqual(self.ok(send(url, payload, **options)), receipt)

        for change in ({'refund_units': 10}, {'client_request_id': 'new-staff-refund'}):
            self.assertEqual(self.client.post(url, {**payload, **change}, format='json').status_code, 400)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('wallet_id', 'amount')),
                         [(payment.wallet_id, -150), (payment.wallet_id, 20)])
        self.assertEqual(AdminAuditLog.objects.filter(path=url, method='POST', status_code=200).count(), 1)
        self.assertEqual(order.refund_records.count(), 1)

    @override_settings(**PLATFORM_FUNDING_SETTINGS)
    def test_legacy_partial_refund_rechecks_original_staff_sms_session(self):
        from console.models import AdminAuditLog
        from django.db import DatabaseError, InterfaceError
        from orders import negotiation_termination
        from stores.context import resolve_store
        from stores.db import transaction
        from users.models import PasswordLoginChallenge

        order, payment, url, payload, receipt = self.completed_legacy_partial_refund()
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'admin:edit']
        role.save(update_fields=['permissions'])
        membership_url = f'/api/admin/admins/{self.admin.admin_membership.pk}/'
        account = self.accounts[self.admin.pk]
        old_phone, new_phone = '13800001123', '13800001124'
        self.ok(self.client.patch(membership_url, {'phone': old_phone}, format='json'))
        auth_url = '/api/admin/auth/password-login'
        credentials = {'username': f'{resolve_store().slug}/{account.username}', 'password': 'pass1234'}
        login = APIClient(HTTP_HOST='admin.esports.club')

        def sms_session(phone):
            with patch('users.password_login.send_verification_code') as send:
                challenge = self.ok(login.post(auth_url, credentials, format='json'))['smsChallenge']
            send.assert_called_once()
            sent_phone, code = send.call_args.args
            self.assertEqual(sent_phone, phone)
            signed = self.ok(login.post(auth_url, {**credentials, 'smsChallenge': challenge, 'smsCode': code},
                                        format='json'))
            return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + signed['token'])

        old_session = sms_session(old_phone)
        verify = negotiation_termination.verify_termination_evidence

        def verify_then_change_phone(execution):
            verify(execution)
            self.ok(self.client.patch(membership_url, {'phone': new_phone}, format='json'))

        receipt_routes = ((False, 'get'), (False, 'post'), (True, 'post'))
        for book_enabled, method in receipt_routes:
            with self.subTest(method=method, book_enabled=book_enabled), override_settings(
                    WALLET_BOOK_WRITE_GATE_ENABLED=book_enabled), transaction.atomic():
                options = {'format': 'json'} if method == 'post' else {}
                with patch.object(negotiation_termination, 'verify_termination_evidence', verify_then_change_phone):
                    denied = getattr(old_session, method)(url, payload, **options)
                self.assertEqual(denied.status_code, 403, denied.data)
                transaction.set_rollback(True)

        self.ok(self.client.patch(membership_url, {'phone': new_phone}, format='json'))
        self.assertEqual(old_session.get(url, payload).status_code, 401)
        self.assertEqual(old_session.post(url, payload, format='json').status_code, 401)
        PasswordLoginChallenge.objects.filter(account=account).update(sms_sent_at=timezone.now() - timedelta(seconds=61))
        current_session = sms_session(new_phone)
        self.assertEqual(self.ok(current_session.get(url, payload)), receipt)
        self.assertEqual(self.ok(current_session.post(url, payload, format='json')), receipt)
        for book_enabled, method in receipt_routes:
            options = {'format': 'json'} if method == 'post' else {}
            for error in (DatabaseError, InterfaceError):
                with self.subTest(method=method, book_enabled=book_enabled, error=error.__name__), override_settings(
                        WALLET_BOOK_WRITE_GATE_ENABLED=book_enabled), patch(
                            'orders.referral_refund_lifecycle.account_for_claims', side_effect=error, create=True):
                    unavailable = getattr(current_session, method)(url, payload, **options)
                    self.assertEqual(unavailable.status_code, 503, unavailable.data)
                    self.assertEqual(unavailable.data['msg'], '门店账号服务暂不可用，请稍后重试')
                with self.subTest(method=method, book_enabled=book_enabled, fault='permissions',
                                  error=error.__name__), override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=book_enabled), patch(
                        'orders.referral_refund_lifecycle.current_refund_staff', side_effect=error):
                    unavailable = getattr(current_session, method)(url, payload, **options)
                    self.assertEqual(unavailable.status_code, 503, unavailable.data)
                    self.assertEqual(unavailable.data['msg'], '门店账号服务暂不可用，请稍后重试')
        self.assertEqual(list(order.transactions.order_by('pk').values_list('wallet_id', 'amount')),
                         [(payment.wallet_id, -150), (payment.wallet_id, 20)])
        self.assertEqual(AdminAuditLog.objects.filter(path=url, method='POST', status_code=200).count(), 1)

    def completed_legacy_partial_refund(self):
        from orders.models import NegotiationProposal, OrderRefund
        from .confirmation import aftersale_deadline

        order, profile, payment, prefix, endpoint = self.open_legacy_partial_refund_case(aftersale_hours=1)
        self.login(self.provider)
        self.ok(self.client.post(prefix + 'complete/', {'completion_image': flow.screenshot()}, format='multipart'))
        order.refresh_from_db()
        deadline = aftersale_deadline(order)
        self.login(self.admin)
        proposal = self.sign_legacy_partial_refund(endpoint, prefix,
            self.legacy_partial_refund_body(profile, 20, 120, {}))
        signed = NegotiationProposal.objects.get(pk=proposal['id'])
        self.assertLessEqual(signed.case_opened_at, order.completed_at)
        self.assertLess(signed.accepted_at, deadline)
        url = endpoint + 'negotiation-execution/'
        payload = {'proposal_id': signed.pk, 'client_request_id': 'original-staff-refund'}
        executed_at = deadline + timedelta(seconds=1)
        with flow.settlement_time(executed_at), patch.object(
                OrderRefund._meta.get_field('created_at'), 'get_default', return_value=executed_at):
            receipt = self.ok(self.client.post(url, payload, format='json'))
        self.assertEqual(receipt['refund_units'], 20)
        self.assertGreater(order.refund_records.get().created_at, deadline)
        return order, payment, url, payload, receipt

    def open_legacy_partial_refund_case(self, *, aftersale_hours=0):
        from json import dumps
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': dumps({'aftersale_hours': aftersale_hours, 'income_freeze_hours': 0, 'version': 1}),
        })
        self.service.price, self.service.commission_rate = 150, 7
        self.service.save(update_fields=['price', 'commission_rate'])
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'escort:deposit_topup', 'roi:view']
        role.save(update_fields=['permissions'])
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'CASH', 0
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
            'amount': profile.effective_deposit_required, 'reason': '隔离线下押金到账', 'reference': 'old-signature-fixture',
            'client_request_id': 'old-signature-deposit',
        }, format='multipart'))
        order = self.new_order()
        self.assertIsNotNone(order.funding_terms)
        pay = order.transactions.get(tx_type='PAY')
        self.assertEqual((pay.amount, pay.coin_units_per_coin), (-150, 10))
        self.assertEqual(list(order.funding_allocations.values_list('kind', 'amount')), [('PREPAID', 150)])
        self.login(self.provider)
        prefix = f'/api/orders/orders/{order.pk}/'
        self.ok(self.client.post(prefix + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [profile.account_id],
            'reason': '钱包升级前的原协商', 'client_request_id': 'old-wallet-agreement-case',
        }, format='json'))
        endpoint = f'/api/admin/aftersales/{case["id"]}/'
        return order, profile, pay, prefix, endpoint

    @staticmethod
    def legacy_partial_refund_body(profile, display_amount, display_income, unit_params):
        return {
            'request_id': 'old-wallet-agreement', 'expected_version': 0, 'refund_units': display_amount,
            'provider_terms': [{'account_id': profile.account_id, 'retained_units': display_income}],
            'explanation': '按原本金退回实际未提供的服务',
            **unit_params,
        }

    def sign_legacy_partial_refund(self, endpoint, prefix, proposal_body):
        proposal = self.ok(self.client.post(endpoint + 'negotiation-proposal/', proposal_body, format='json'))
        for user in (self.boss, self.provider):
            self.login(user)
            accepted = self.ok(self.client.post(prefix + 'negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
            self.assertEqual(accepted['refund_units'], proposal_body['refund_units'])
        self.login(self.admin)
        return proposal

    def exercise_legacy_partial_refund_after_cutover(self, *, propose_after_cutover=False):
        from django.db.models import F
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from engagement.models import PointFundingLot
        from orders.legacy_negotiation_wallet import EVIDENCE_KEY
        from orders.models import NegotiationProposal, OrderRefund
        from stores.db import transaction
        from wallet.models import CashDepositTopup, get_platform_wallet
        from wallet.services import get_wallet

        order, profile, pay, prefix, endpoint = self.open_legacy_partial_refund_case()
        recipient = get_wallet(account_id=profile.account_id, user_id=profile.user_id)
        shop = get_platform_wallet()
        shop_before = shop.balance * 10

        def switch_wallets():
            Wallet.objects.filter(pk__in=(pay.wallet_id, recipient.pk, shop.pk)).update(coin_units_per_coin=100,
                balance=F('balance') * 10, frozen_amount=F('frozen_amount') * 10,
                total_recharge=F('total_recharge') * 10, total_gift=F('total_gift') * 10)
            PointFundingLot.objects.filter(account_id=order.customer_account_id).update(coin_units_per_coin=100,
                remaining=F('remaining') * 10, gift_remaining=F('gift_remaining') * 10)
            SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})

        proposal_path = endpoint + 'negotiation-proposal/'
        unit_params = {'coin_units_per_coin': 100} if propose_after_cutover else {}
        display_amount = 200 if propose_after_cutover else 20
        display_income = 1200 if propose_after_cutover else 120
        if propose_after_cutover:
            switch_wallets()
            editor = self.ok(self.client.get(proposal_path))
            self.assertEqual(editor['coin_units_per_coin'], 100)
            estimate = self.ok(self.client.get(endpoint + 'negotiation-preview/', {'refund_units': 200, **unit_params}))
            self.assertEqual((estimate['coin_units_per_coin'], estimate['refund_units'],
                              estimate['provider_terms'][0]['retained_units']), (100, 200, 1200))
            funding = self.ok(self.client.get(endpoint + 'negotiation-funding/', {'refund_units': 200, **unit_params}))
            self.assertEqual((funding['coin_units_per_coin'], funding['refund_units'],
                              funding['providers'][0]['pending_income_units']), (100, 200, 200))
        proposal_body = self.legacy_partial_refund_body(profile, display_amount, display_income, unit_params)
        if propose_after_cutover:
            wrong_units = self.client.post(proposal_path, {**proposal_body, 'coin_units_per_coin': 10}, format='json')
            self.assertNotEqual(wrong_units.data['code'], 0, wrong_units.data)
            self.assertFalse(NegotiationProposal.objects.exists())
        proposal = self.sign_legacy_partial_refund(endpoint, prefix, proposal_body)
        self.assertEqual((proposal['refund_units'], proposal.get('coin_units_per_coin', 10)),
                         (display_amount, 100 if propose_after_cutover else 10))
        signed = NegotiationProposal.objects.get(pk=proposal['id'])
        self.assertIsNone(signed.precise_basis)
        self.assertEqual(signed.api_coin_units_per_coin, 100 if propose_after_cutover else None)
        self.assertEqual((signed.refund_units, signed.provider_terms[0]['retained_units']), (20, 120))
        if not propose_after_cutover:
            switch_wallets()
        self.login(self.admin)
        recovered = self.ok(self.client.post(proposal_path, proposal_body, format='json'))
        self.assertEqual((recovered['id'], recovered['refund_units'], recovered.get('coin_units_per_coin', 10)),
                         (signed.pk, display_amount, 100 if propose_after_cutover else 10))
        editor = self.ok(self.client.get(proposal_path))
        self.assertEqual((editor['coin_units_per_coin'], editor['proposal']['refund_units'],
                          editor['proposal'].get('coin_units_per_coin', 10)),
                         (100, display_amount, 100 if propose_after_cutover else 10))
        funding = self.ok(self.client.get(endpoint + 'negotiation-funding/', {'refund_units': display_amount, **unit_params}))
        self.assertEqual((funding['refund_units'], funding.get('coin_units_per_coin', 10)),
                         (display_amount, 100 if propose_after_cutover else 10))
        with transaction.atomic():
            SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).update(value='unknown')
            self.assertEqual(self.ok(self.client.post(proposal_path, proposal_body, format='json')), recovered)
            self.assertEqual(self.ok(self.client.get(endpoint + 'negotiation-funding/', {
                'refund_units': display_amount, **unit_params,
            }))['refund_units'], display_amount)
            transaction.set_rollback(True)
        if propose_after_cutover:
            same_economics = {**proposal_body, 'refund_units': 20, 'coin_units_per_coin': 10,
                              'provider_terms': [{'account_id': profile.account_id, 'retained_units': 120}]}
            conflict = self.client.post(proposal_path, same_economics, format='json')
            self.assertEqual(conflict.status_code, 409, conflict.data)
            with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
                self.assertEqual(self.ok(self.client.post(proposal_path, proposal_body, format='json')), recovered)
                persisted_funding = self.ok(self.client.get(endpoint + 'negotiation-funding/', {
                    'refund_units': 200, **unit_params,
                }))
                self.assertEqual((persisted_funding['coin_units_per_coin'], persisted_funding['refund_units']), (100, 200))
        execute = endpoint + 'negotiation-execution/'
        request = {'proposal_id': proposal['id'], 'client_request_id': 'old-wallet-agreement-execute'}
        lot = order.funding_allocations.get().lot
        buyer_before = Wallet.objects.values_list('balance', flat=True).get(pk=pay.wallet_id)
        with transaction.atomic():
            PointFundingLot.objects.filter(pk=lot.pk).update(coin_units_per_coin=10)
            self.assertNotEqual(self.client.post(execute, request, format='json').data['code'], 0)
            self.assertFalse(order.refund_records.exists())
            self.assertEqual(Wallet.objects.get(pk=pay.wallet_id).balance, buyer_before)
            transaction.set_rollback(True)
        result = self.ok(self.client.post(execute, request, format='json'))
        refund = order.refund_records.get()
        credit = verify_refund_wallet_event(refund)
        self.assertEqual((refund.amount, credit.amount, credit.coin_units_per_coin), (20, 200, 100))
        self.assertEqual((result['refund_units'], result['coin_units_per_coin'], result['wallet_amount'],
                          result['wallet_coin_units_per_coin']), (display_amount, 100 if propose_after_cutover else 10, 200, 100))
        self.assertEqual(order.funding_allocations.get().refunded_amount, 20)
        self.assertEqual(Wallet.objects.get(pk=pay.wallet_id).balance, buyer_before + 200)
        self.assertEqual(PointFundingLot.objects.get(pk=lot.pk).remaining, lot.remaining + 200)
        self.assertEqual(self.ok(self.client.post(execute, request, format='json')), result)
        self.login(self.provider)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        recipient.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((recipient.balance, shop.balance), (1200, shop_before + 100))
        order.refresh_from_db()
        self.assertIsNotNone(order.consumption_confirmed_at)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -150, 10), ('REFUND', 200, 100), ('INCOME', 1200, 100), ('SHOP_INCOME', 100, 100)])
        self.assertEqual(self.ok(self.client.get(execute, request)), result)
        self.assertEqual(self.ok(self.client.post(proposal_path, proposal_body, format='json')), recovered)
        end = timezone.now() + timedelta(seconds=1)
        revenue = period_revenue(pay.created_at, end)
        self.assertEqual((revenue['paid_units'], revenue['refunded_units'], revenue['invalid_order_ids']), (150, 20, []))
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=True):
            self.login(self.admin)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
            self.assertEqual(detail['settlement_status'], 'SETTLED')
            self.assertEqual(detail['refund_summary']['records'][0]['wallet_credit'],
                             {'amount': 200, 'coin_units_per_coin': 100, 'transaction_id': credit.pk})
            report_path = f'/api/admin/reports/{report.pk}/'
            report_detail = self.ok(self.client.get(report_path))
            self.assertEqual((report_detail['settlement_status'], report_detail['payout_amount']), ('SETTLED', 1200))
            with transaction.atomic():
                order.transactions.filter(tx_type='INCOME').update(amount=1201, balance_after=F('balance_before') + 1201)
                broken = self.ok(self.client.get(report_path))
                self.assertEqual((broken['settlement_status'], broken['payout_amount']), ('REVIEW', None))
                transaction.set_rollback(True)
            with transaction.atomic():
                topup = CashDepositTopup.objects.get(profile=profile)
                Transaction.objects.filter(pk=topup.platform_transaction_id).update(order=order, tx_type='SHOP_INCOME')
                broken = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
                self.assertEqual(broken['settlement_status'], 'REVIEW')
                transaction.set_rollback(True)
            self.login(self.boss)
            detail = self.ok(self.client.get(prefix))
            self.assertEqual(detail['refund_summary']['records'][0]['wallet_credit']['amount'], 200)
            self.login(self.provider)
            detail = self.ok(self.client.get(prefix))
            self.assertNotIn('wallet_credit', detail['refund_summary']['records'][0])
            self.assertEqual(detail['settlement_status'], 'SETTLED')
        self.login(self.admin)
        with transaction.atomic():
            effects = {key: value for key, value in refund.benefit_effects.items() if key != EVIDENCE_KEY}
            OrderRefund.objects.filter(pk=refund.pk).update(benefit_effects=effects)
            self.assertNotEqual(self.client.get(execute, request).data['code'], 0)
            self.assertIn(order.pk, period_revenue(pay.created_at, end)['invalid_order_ids'])
            transaction.set_rollback(True)
        current = NegotiationProposal.objects.get(pk=signed.pk)
        self.assertEqual((current.terms_hash, current.precise_basis, current.provider_terms),
                         (signed.terms_hash, signed.precise_basis, signed.provider_terms))

    def exercise_selected_principal_refund(self, *, fixed_commission=None, mixed=False, verify_compensation_source=False):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import ordinary_negotiation_cost, period_revenue
        from engagement.license_points_review import _verify_award_sources
        from engagement.models import OrderFundingAllocation, PointFundingLot, PointLedger
        from orders.models import NegotiationProposal
        from stores.db import transaction

        full = fixed_commission is not None
        refunded_amount = 3000 if full else 500
        retained = 0 if full else 2290
        shop_income = fixed_commission * 10 if full else 10 if mixed else 210
        buyer_before = 100 if mixed else 1000
        order, buyer, provider, shop = self._buy_precise_mixed_service(pure_principal=not mixed,
            fixed_commission=fixed_commission, verify_compensation_source=verify_compensation_source)
        if full:
            Wallet.objects.filter(pk=provider.pk).update(balance=shop_income - 1, frozen_amount=500)
        prefix = f'/api/orders/orders/{order.pk}/'
        self.login(self.provider)
        self.ok(self.client.post(prefix + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'roi:view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        provider_id = self.accounts[self.provider.pk].pk
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [provider_id],
            'reason': '选择式本金原路退服务款', 'client_request_id': 'case-selected-principal',
        }, format='json'))
        case_path = f'/api/admin/aftersales/{case["id"]}/'
        response = self.client.get(case_path + 'negotiation-preview/',
                                   {'refund_units': refunded_amount, 'coin_units_per_coin': 100})
        if mixed:
            for beyond_scope in (2800, 2900, 3000):
                rejected = self.client.get(case_path + 'negotiation-preview/',
                                           {'refund_units': beyond_scope, 'coin_units_per_coin': 100})
                self.assertEqual(rejected.status_code, 400, rejected.data)
            self.assertFalse(order.refund_records.exists())
            self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, buyer_before)
        preview = self.ok(response)
        self.assertEqual((preview['refund_units'], preview['provider_terms'][0]['retained_units']),
                         (refunded_amount, retained))
        terms = {'request_id': 'propose-selected-principal', 'expected_version': 0, 'refund_units': refunded_amount,
                 'coin_units_per_coin': 100, 'explanation': '退款按原本金来源',
                 'provider_terms': [{'account_id': provider_id, 'retained_units': retained}]}
        proposal = self.ok(self.client.post(case_path + 'negotiation-proposal/', terms, format='json'))
        proposal_row = NegotiationProposal.objects.get(pk=proposal['id'])
        selected = proposal_row.precise_basis['selected_principal']
        self.assertEqual(selected['version'], 2 if mixed else 1)
        if mixed:
            self.assertEqual((selected['principal_hundredths'], selected['gift_hundredths'], selected['compensation_hundredths']),
                             (2800, 100, 100))
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(prefix + 'negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        execute = case_path + 'negotiation-execution/'
        body = {'proposal_id': proposal['id'], 'client_request_id': 'execute-selected-principal'}
        source_lot = order.funding_allocations.filter(kind='PREPAID').order_by('pk').last().lot
        self.assertEqual(source_lot.remaining, 0 if mixed else 1000)
        with transaction.atomic():
            PointFundingLot.objects.filter(pk=source_lot.pk).update(coin_units_per_coin=10)
            wrong_unit = self.client.post(execute, body, format='json')
            self.assertNotEqual(wrong_unit.data['code'], 0, wrong_unit.data)
            self.assertIn('原本金批次记账单位待核对', wrong_unit.data['msg'])
            self.assertFalse(order.refund_records.exists())
            self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, buyer_before)
            transaction.set_rollback(True)
        if full:
            rejected = self.client.post(execute, body, format='json')
            self.assertNotEqual(rejected.data['code'], 0, rejected.data)
            self.assertFalse(order.refund_records.exists())
            Wallet.objects.filter(pk=provider.pk).update(balance=shop_income)
        result = self.ok(self.client.post(execute, body, format='json'))
        self.assertEqual(self.ok(self.client.post(execute, body, format='json')), result)
        allocations = [(1, 1), (2799, 499), (100, 0), (100, 0)] if mixed else [(1, 1), (2999, refunded_amount - 1)]
        self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('amount', 'refunded_amount')), allocations)
        order.refresh_from_db()
        refund = order.refund_records.get()
        self.assertEqual((refund.customer_transaction.amount, verify_refund_wallet_event(refund).pk),
                         (refunded_amount, refund.customer_transaction_id))
        self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, buyer_before + refunded_amount)
        self.assertEqual(Wallet.objects.get(pk=provider.pk).balance, 0)
        self.assertFalse(PointLedger.objects.filter(event_key=f'order:{order.pk}:points').exists())
        rows = list(order.funding_allocations.order_by('pk'))
        with transaction.atomic():
            OrderFundingAllocation.objects.filter(pk=rows[0].pk).update(refunded_amount=0)
            if not full:
                OrderFundingAllocation.objects.filter(pk=rows[1].pk).update(refunded_amount=refunded_amount)
            failed = self.client.get(execute, body)
            self.assertNotEqual(failed.data['code'], 0, failed.data)
            end = refund.customer_transaction.created_at + timedelta(seconds=1)
            self.assertIn(order.pk, period_revenue(order.created_at, end)['invalid_order_ids'])
            transaction.set_rollback(True)
        if mixed:
            self.assertEqual([row.lot.remaining for row in rows], [1, 499, 100, 0])
            with transaction.atomic():
                OrderFundingAllocation.objects.filter(pk=rows[1].pk).update(refunded_amount=399)
                OrderFundingAllocation.objects.filter(pk=rows[2].pk).update(refunded_amount=100)
                self.assertNotEqual(self.client.get(execute, body).data['code'], 0)
                transaction.set_rollback(True)
        self.login(self.provider)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        expected = [('PAY', -3000, 100), ('REFUND', refunded_amount, 100),
                    ('REFUND', -shop_income, 100) if full else ('INCOME', retained, 100), ('SHOP_INCOME', shop_income, 100)]
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         expected)
        provider.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((provider.balance, provider.frozen_amount, shop.balance),
                         (retained, 500 if full else 0, shop_income))
        order.refresh_from_db()
        self.assertEqual((order.funding_award_refunded_principal, order.payment_status),
                         (refunded_amount, 'REFUNDED' if full else 'PARTIALLY_REFUNDED'))
        awarded = PointLedger.objects.filter(event_key=f'order:{order.pk}:points')
        if full:
            self.assertFalse(awarded.exists())
        else:
            self.assertEqual(awarded.get().amount, 230 if mixed else 250)
        _verify_award_sources(order)
        confirmed = ConsumptionConfirmation.objects.get(order=order)
        self.assertEqual((confirmed.amount, confirmed.refunded_amount), (300, refunded_amount // 10))
        self.assertEqual(self.ok(self.client.get(execute, body)), result)
        self.assertEqual(NegotiationProposal.objects.get(pk=proposal_row.pk).terms_hash, proposal_row.terms_hash)
        self.assertEqual(NegotiationProposal.objects.get(pk=proposal_row.pk).precise_basis, proposal_row.precise_basis)
        if mixed:
            refund_at = refund.customer_transaction.created_at
            payment_at = order.precise_settlement.payment.created_at
            end = timezone.now() + timedelta(seconds=1)
            payment_cost = ordinary_negotiation_cost(order, payment_at, refund_at)
            refund_cost = ordinary_negotiation_cost(order, refund_at, end)
            self.assertEqual((payment_cost['provider'], payment_cost['gift_compensation'],
                              refund_cost['provider'], refund_cost['gift_compensation']), (2790, 20, -500, 0))
            day = timezone.localdate().isoformat()
            roi = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))['operating']
            self.assertEqual((roi['net_consumption_fen'], roi['provider_cost_fen'], roi['realized_shop_income_fen'],
                              roi['gift_compensation_cost_fen'], roi['unknown_cost_order_ids']), (250, 229, 1, 20, []))
        return order

    @override_settings(BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True)
    def test_precise_single_mixed_payment_posts_only_verified_principal_as_earnings(self):
        from console.roi_period import period_revenue
        from engagement.license_points_review import _principal, _verify_award_sources
        from engagement.models import OrderFundingAllocation, PointLedger
        from types import SimpleNamespace

        order, _, provider, shop = self._buy_precise_mixed_service()
        self.finish(order)
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        provider.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((provider.balance, shop.balance), (2790, 10))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -3000, 100), ('INCOME', 2790, 100), ('SHOP_INCOME', 10, 100)])
        self.assertEqual(PointLedger.objects.get(event_key=f'order:{order.pk}:points').amount, 280)
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        _verify_award_sources(order)
        self.assertEqual(_principal(order, SimpleNamespace(points_amount=280)), (280, 0, 100))
        end = timezone.now() + timedelta(seconds=1)
        self.assertEqual(period_revenue(order.precise_settlement.payment.created_at, end)['paid_units'], 300)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'roi:view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        day = timezone.localdate().isoformat()
        roi = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))['operating']
        self.assertEqual((roi['provider_cost_fen'], roi['realized_shop_income_fen'], roi['gift_compensation_cost_fen'],
                          roi['unknown_cost_order_ids']), (279, 1, 20, []))
        self.login(self.provider)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((detail['settlement_status'], detail['precise_income']['posted_income']), ('SETTLED', 2790))
        sources = list(order.funding_allocations.filter(kind='PREPAID').order_by('pk'))
        OrderFundingAllocation.objects.filter(pk=sources[0].pk).update(amount=2)
        OrderFundingAllocation.objects.filter(pk=sources[1].pk).update(amount=2798)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((detail['settlement_status'], detail['precise_income']['posted_income']), ('REVIEW', None))
        self.assertIn(order.pk, period_revenue(order.precise_settlement.payment.created_at, end)['invalid_order_ids'])
        for source in sources:
            OrderFundingAllocation.objects.filter(pk=source.pk).update(amount=source.amount)
        Order.objects.filter(pk=order.pk).update(funding_terms={**order.funding_terms, 'coin_units_per_coin': 10})
        self.assertIn(order.pk, period_revenue(order.precise_settlement.payment.created_at, end)['invalid_order_ids'])

    @override_settings(BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True)
    def test_precise_single_mixed_payment_full_prestart_refund_restores_every_lot(self):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from engagement.models import PointLedger

        order, buyer, provider, shop = self._buy_precise_mixed_service()
        self.login(self.admin)
        path = f'/api/admin/orders/{order.pk}'
        quote = self.ok(self.client.get(f'{path}/refund-preview/'))
        self.assertEqual((quote['wallet_credit_amount'], quote['wallet_coin_units_per_coin']), (3000, 100))
        payload = {'reason': '原混合资金未开工全退', 'plan_token': quote['plan_token'],
                   'client_request_id': 'precise-mixed-first-refund'}
        refund = self.ok(self.client.post(f'{path}/refund/', payload, format='json'))
        record = order.refund_records.get()
        actual = {'amount': 3000, 'coin_units_per_coin': 100, 'transaction_id': record.customer_transaction_id}
        self.assertEqual(refund['refund_summary']['records'][0]['wallet_credit'], actual)
        recovered = self.ok(self.client.post(f'{path}/refund/', payload, format='json'))
        self.assertEqual(recovered['refund_summary']['records'][0]['wallet_credit'], actual)
        self.assertEqual(verify_refund_wallet_event(record).pk, record.customer_transaction_id)
        self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('refunded_amount', 'lot__remaining')),
                         [(1, 1), (2799, 2799), (100, 200), (100, 100)])
        for wallet in (buyer, provider, shop):
            wallet.refresh_from_db()
        self.assertEqual((buyer.balance, provider.balance, shop.balance), (3100, 0, 0))
        self.assertEqual(order.transactions.count(), 2)
        self.assertFalse(PointLedger.objects.filter(order=order).exists())
        start = order.precise_settlement.payment.created_at
        self.assertEqual(period_revenue(start, timezone.now() + timedelta(seconds=1))['net_units'], 0)

    def _buy_precise_addon(self, commission_rate=7, *, mixed=False, before_payment=None, settlement_hours=0, addon_price=None,
                           with_cash_receipt=False, selected_main=False):
        from json import dumps

        from orders.models import GameCategory, OrderAddonPayment, ServiceAddonConfiguration, ServiceAddonPriceOption
        from orders.tests.factories import make_service
        from wallet.models import get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': dumps({'aftersale_hours': settlement_hours, 'income_freeze_hours': settlement_hours, 'version': 1}),
        })
        profile = self.provider.escort_profile
        profile.deposit_mode = 'CASH'
        profile.deposit_paid = 0 if with_cash_receipt else profile.effective_deposit_required
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        buyer = get_wallet(user=self.boss, account=self.accounts[self.boss.pk])
        recipient = get_wallet(user=self.provider, account=profile.account)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk__in=(buyer.pk, recipient.pk, shop.pk)).update(coin_units_per_coin=100)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'wallet:adjust', 'support:edit', 'roi:view']
        if with_cash_receipt:
            role.permissions = [*role.permissions, 'escort:deposit_topup']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        if with_cash_receipt:
            self.ok(self.client.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                'amount': profile.effective_deposit_required, 'reason': '隔离测试混合加购现金押金',
                'reference': 'MIXED-ADDON-CASH-DEP', 'client_request_id': 'mixed-addon-cash-deposit-receipt',
            }, format='json'))
        addon_price = addon_price if addon_price is not None else (400 if mixed else 100)
        addon_amount = addon_price * 10
        second_principal = addon_amount - 1 - (200 if mixed else 0)
        funding = [('PREPAID', 1501), ('PREPAID', second_principal)]
        if mixed:
            funding += [('GIFT', 100), ('COMPENSATION', 100)]
        for index, (kind, amount) in enumerate(funding, 1):
            self.ok(self.client.post(f'/api/admin/wallets/{buyer.pk}/adjust/', {
                'amount': amount, 'coin_units_per_coin': 100, 'balance_kind': kind,
                'remark': '隔离本金批次核对', 'client_request_id': f'precise-addon-principal-{index}',
            }, format='json'))
        game = GameCategory.objects.create(name='隔离加购分类')
        self.service.game_category, self.service.price, self.service.commission_rate = game, 150, commission_rate
        self.service.save(update_fields=['game_category', 'price', 'commission_rate'])
        profile.service_items.add(self.service)
        addon = make_service(name='隔离加购', game_category=game, is_addon=True)
        config = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon,
            enabled=True, condition_mode='NONE', version=1)
        ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=addon_price)
        self.login(self.boss)
        main_payload = {
            'service_id': self.service.pk, 'provider_id': profile.account_id, 'support_contact_id': self.card.pk,
            'client_request_id': 'precise-single-addon-main',
        }
        if selected_main:
            self.enterContext(override_settings(BOSS_FUNDING_SELECTION_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True))
            main_payload.update(coin_units_per_coin=100, expected_amount=1500,
                                gift_balance_amount=0, compensation_balance_amount=0)
        order_id = self.ok(self.client.post('/api/orders/create/', main_payload, format='json'))['id']
        order = Order.objects.get(pk=order_id)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/', {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.boss)
        path = f'/api/orders/orders/{order_id}/addons/'
        selection = {'addon_id': addon.pk, 'provider_account_id': profile.account_id,
                     'unit': 'HOUR', 'quantity': 1, 'configuration_version': 1}
        quote = self.ok(self.client.post(path + 'quote/', selection, format='json'))
        self.assertTrue(quote['intent_available'], quote)
        if mixed:
            from stores.db import transaction

            extra_gift = ((addon_amount * commission_rate // 100 - 200) // 100 + 1) * 100
            with transaction.atomic():
                self.login(self.admin)
                self.ok(self.client.post(f'/api/admin/wallets/{buyer.pk}/adjust/', {
                    'amount': extra_gift, 'coin_units_per_coin': 100, 'balance_kind': 'GIFT',
                    'remark': '可用余额足额但本金不足的隔离验收', 'client_request_id': 'precise-addon-extra-gift',
                }, format='json'))
                self.login(self.boss)
                short = self.ok(self.client.post(path + 'intents/', {**selection,
                    'request_id': 'precise-addon-short-principal', 'expected_amount': quote['amount_raw'],
                    'coin_units_per_coin': 100, 'gift_balance_amount': 100 + extra_gift, 'compensation_balance_amount': 100,
                }, format='json'))
                self.assertFalse(short['payment_available'])
                rejected = self.client.post(f'{path}intents/{short["id"]}/pay/', {}, format='json')
                self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, addon_amount + extra_gift)
                transaction.set_rollback(True)
        intent = self.ok(self.client.post(path + 'intents/', {**selection,
            'request_id': 'precise-addon-intent', 'expected_amount': quote['amount_raw'],
            'coin_units_per_coin': quote['coin_units_per_coin'],
            'gift_balance_amount': 100 if mixed else 0, 'compensation_balance_amount': 100 if mixed else 0,
        }, format='json'))
        self.assertTrue(intent['payment_available'])
        if mixed:
            self.assertEqual(intent['source_raw'], {'principal': addon_amount - 200, 'gift': 100, 'compensation': 100})
        payment_path = f'{path}intents/{intent["id"]}/pay/'
        if before_payment is not None:
            before_payment(payment_path, buyer, intent)
        result = self.ok(self.client.post(payment_path, {}, format='json'))
        payment = OrderAddonPayment.objects.get(pk=result['payment_id'])
        self.assertEqual((payment.buyer_transaction.amount, payment.buyer_transaction.coin_units_per_coin),
                         (-addon_amount, 100))
        self.assertEqual(list(payment.allocations.order_by('pk').values_list('kind', 'amount')), [
            ('PREPAID', 1), ('PREPAID', second_principal), *funding[2:],
        ])
        self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 0)
        self.assertEqual(Wallet.objects.get(pk=recipient.pk).balance, 0)
        self.assertEqual(self.ok(self.client.post(payment_path, {}, format='json')), result)
        return order, payment, buyer, recipient, shop, payment_path, result

    @skipUnlessDBFeature('has_select_for_update')
    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_addon_case_cannot_cross_its_deadline_while_opening(self):
        from unittest.mock import Mock

        from common.mysql_test_support import mysql_settlement_time
        from engagement.confirmation import aftersale_deadline
        from site_messages.models import AfterSaleOpenNotice
        from wallet.settlement_clocks import ClockUnavailable

        order, payment, buyer, recipient, shop, _, _ = self._buy_precise_addon(mixed=True, settlement_hours=2)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        order.refresh_from_db()
        deadline = aftersale_deadline(order)
        payload = {'order_id': order.pk, 'reason': '核对超过原售后截止的开案', 'addon_payment_id': payment.pk,
                   'affected_provider_account_ids': [payment.intent.provider_id],
                   'affected_segment_ids': [payment.intent.segment_id], 'client_request_id': 'addon-deadline-race'}
        observed_before_lock = deadline - timedelta(microseconds=1)
        self.login(self.admin)
        with patch('wallet.settlement_clocks.sample', side_effect=ClockUnavailable('隔离时钟暂不可读')):
            unavailable = self.client.post('/api/admin/aftersales/open-negotiation/', payload, format='json')
        self.assertEqual(unavailable.status_code, 503, unavailable.data)
        self.assertFalse(order.aftersales.exists())
        with mysql_settlement_time(deadline):
            app_clock = Mock(wraps=timezone)
            app_clock.now.side_effect = [observed_before_lock, observed_before_lock, deadline]
            with patch('orders.aftersale.timezone', app_clock):
                denied = self.client.post('/api/admin/aftersales/open-negotiation/', payload, format='json')
            self.assertEqual(denied.status_code, 400, denied.data)
        self.assertFalse(order.aftersales.exists())
        self.assertFalse(AfterSaleOpenNotice.objects.filter(case__order=order).exists())
        self.assertFalse(payment.refund_proposals.exists())
        self.assertEqual(list(Wallet.objects.filter(pk__in=(buyer.pk, recipient.pk, shop.pk)).values_list('balance', flat=True)),
                         [0, 0, 0])

    @skipUnlessDBFeature('has_select_for_update')
    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def test_timely_precise_addon_case_keeps_the_original_fee_pending_until_next_month(self):
        from common.mysql_test_support import mysql_settlement_time
        from console.payroll_calculation import month_bounds
        from engagement.confirmation import aftersale_deadline, process_order
        from orders.platform_service_fee_period import fee_period
        from stores.db import transaction

        original_month = timezone.localdate().replace(day=1)
        next_month = (original_month + timedelta(days=32)).replace(day=1)
        boundary, _ = month_bounds(next_month)
        purchase_at = boundary - timedelta(hours=3)
        with mysql_settlement_time(purchase_at):
            self.authorize_platform_service_fee_store()
            order, payment, buyer, provider_wallet, shop, _, _ = self._buy_precise_addon(mixed=True, settlement_hours=2)
        with mysql_settlement_time(purchase_at + timedelta(minutes=10)):
            self.login(self.provider)
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
                'completion_image': flow.screenshot(),
            }, format='multipart'))
            self._approve_precise_report(order, self.provider)
        order.refresh_from_db()
        opened_at = purchase_at + timedelta(minutes=30)
        payload = {'order_id': order.pk, 'reason': '跨月核对原加购部分退款', 'addon_payment_id': payment.pk,
                   'affected_provider_account_ids': [payment.intent.provider_id],
                   'affected_segment_ids': [payment.intent.segment_id], 'client_request_id': 'month-end-addon-original'}
        case_path = '/api/admin/aftersales/open-negotiation/'
        next_period = boundary + timedelta(hours=1)
        self.assertLess(opened_at, aftersale_deadline(order))
        self.assertLess(aftersale_deadline(order), next_period)
        with mysql_settlement_time(opened_at):
            self.login(self.admin)
            case = self.ok(self.client.post(case_path, payload, format='json'))
            opening = order.aftersales.get(pk=case['id'])
            self.assertEqual(opening.created_at, opened_at)
            self.assertEqual(opening.history[-1]['created_at'], opening.created_at.isoformat())
            stem = f'orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
            proposals = '/api/admin/' + stem
            terms = {'case_id': case['id'], 'case_request_id': payload['client_request_id'],
                     'request_id': 'month-end-addon-proposal', 'create_only': True, 'coin_units_per_coin': 100,
                     'amount_raw': 500, 'explanation': '协商退回原付款五店币'}
            with patch('django.utils.timezone.now', return_value=opened_at - timedelta(seconds=1)):
                clock_behind = self.client.post(proposals, terms, format='json')
            self.assertEqual(clock_behind.status_code, 503, clock_behind.data)
            self.assertFalse(payment.refund_proposals.exists())
        with mysql_settlement_time(next_period):
            process_order(order.pk)
            order.refresh_from_db()
            self.assertIsNone(order.settled_at)
            self.assertFalse(payment.settlements.exists())
            self.assertFalse(order.platform_service_fees.exists())
            self.assertEqual(fee_period(original_month)['net_coin_hundredths'], 0)
            self.assertEqual(fee_period(next_month)['net_coin_hundredths'], 0)
            self.assertEqual(self.ok(self.client.post(case_path, payload, format='json'))['id'], case['id'])
            proposal = self.ok(self.client.post(proposals, terms, format='json'))
            decision = f'/api/orders/{stem}{proposal["id"]}/'
            for user in (self.boss, self.provider):
                self.login(user)
                self.ok(self.client.post(decision, {'accepted': True}, format='json'))
            self.login(self.admin)
            execute = f'{proposals}{proposal["id"]}/execute/'
            with patch('orders.addon_refund._execution_receipt', return_value=None):
                broken = self.client.post(execute, {}, format='json')
            self.assertEqual(broken.status_code, 400, broken.data)
            self.assertFalse(payment.refund_records.exists())
            self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 0)
            receipt = self.ok(self.client.post(execute, {}, format='json'))['execution_receipt']
            self.assertEqual((receipt['wallet_amount'], receipt['executed_at']), (500, next_period))
            self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {
                'resolution': '已沿原加购付款退回'}, format='json'))
            rejected = self.client.post(case_path, {**payload, 'client_request_id': 'month-end-addon-too-late'}, format='json')
            self.assertEqual(rejected.status_code, 400, rejected.data)
            self.assertFalse(order.platform_service_fees.exists())
        with mysql_settlement_time(next_period + timedelta(seconds=1)):
            process_order(order.pk)
            order.refresh_from_db()
            self.assertIsNotNone(order.settled_at)
            fee = order.platform_service_fees.get(payment=payment.buyer_transaction)
            self.assertEqual((fee.net_original_coin_hundredths, fee.fee_coin_hundredths), (3500, 35))
            self.assertEqual((Wallet.objects.get(pk=buyer.pk).balance, Wallet.objects.get(pk=provider_wallet.pk).balance,
                              Wallet.objects.get(pk=shop.pk).balance), (500, 4615, 185))
            old_fees, next_fees = fee_period(original_month), fee_period(next_month)
            self.assertEqual((old_fees['net_coin_hundredths'], next_fees['net_coin_hundredths'],
                              next_fees['reversed_coin_hundredths']), (0, 50, 0))
            self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(service_aftersale_hours=0)
                self.assertNotEqual(self.client.post(execute, {}, format='json').data['code'], 0)
                transaction.set_rollback(True)

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_mixed_addon_returns_original_principal_and_posts_net_income(self):
        from rest_framework.exceptions import ValidationError
        from console.payroll_refund_performance import monthly_payment_refund_events
        from console.roi_period import _verified_addon_costs, period_revenue
        from engagement.models import PointFundingLot
        from orders.models import OrderAddonConsumption
        from stores.db import transaction

        order, payment, buyer, recipient, shop, payment_path, paid = self._buy_precise_addon(mixed=True)
        self.assertEqual((payment.principal, payment.provider_income, payment.store_income,
                          payment.funding_required), (380, 372, 8, 0))
        month = timezone.localdate().replace(day=1)
        with transaction.atomic():
            first, second = list(payment.allocations.order_by('pk'))[:2]
            unrelated = PointFundingLot.objects.create(account=first.lot.account, kind='PREPAID',
                source_key='isolation:unrelated-mixed-addon-lot', remaining=0, coin_units_per_coin=100)
            payment.allocations.filter(pk=second.pk).update(lot=unrelated)
            self.assertNotEqual(self.client.post(payment_path, {}, format='json').data['code'], 0)
            self.assertEqual(period_revenue(payment.paid_at, timezone.now())['invalid_order_ids'], [order.pk])
            with self.assertRaises(ValidationError):
                monthly_payment_refund_events(month)
            transaction.set_rollback(True)
        self.assertEqual(self.ok(self.client.post(payment_path, {}, format='json')), paid)
        self.login(self.admin)
        case_body = {'order_id': order.pk, 'reason': '混合加购部分未履约', 'addon_payment_id': payment.pk,
                     'affected_provider_account_ids': [payment.intent.provider_id],
                     'affected_segment_ids': [payment.intent.segment_id], 'client_request_id': 'mixed-addon-case'}
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', case_body, format='json'))
        path = f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
        body = {'case_id': case['id'], 'case_request_id': case_body['client_request_id'],
                'request_id': 'mixed-addon-refund', 'create_only': True, 'coin_units_per_coin': 100,
                'explanation': '老板和陪玩确认原本金部分退还'}
        for invalid in (4100, 3850):
            rejected = self.client.post(path, {**body, 'amount_raw': invalid}, format='json')
            self.assertNotEqual(rejected.data['code'], 0, rejected.data)
        proposal = self.ok(self.client.post(path, {**body, 'amount_raw': 500}, format='json'))
        self.assertEqual([(row['kind'], row['amount_raw']) for row in proposal['refund_sources']],
                         [('PREPAID', 1), ('PREPAID', 499)])
        decide = f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
        for user in (self.boss, self.provider):
            self.login(user)
            signed = self.ok(self.client.post(decide, {'accepted': True}, format='json'))
            self.assertEqual((signed['amount_raw'], signed['coin_units_per_coin']), (500, 100))
        self.login(self.admin)
        execute = f'{path}{proposal["id"]}/execute/'
        from orders.models import OrderAddonRefundProposal

        stored = OrderAddonRefundProposal.objects.get(pk=proposal['id'])
        with transaction.atomic():
            stored.decisions.filter(role='BOSS').update(decided_at=None)
            rejected = self.client.post(execute, {}, format='json')
            self.assertNotEqual(rejected.data['code'], 0, rejected.data)
            self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 0)
            self.assertFalse(payment.refund_records.exists())
            transaction.set_rollback(True)
        receipt = self.ok(self.client.post(execute, {}, format='json'))['execution_receipt']
        self.assertEqual((receipt['wallet_amount'], receipt['coin_units_per_coin']), (500, 100))
        refund = payment.refund_records.get()
        with transaction.atomic():
            credit = refund.buyer_transaction
            payment.refund_records.update(buyer_coin_units_per_coin=10)
            Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10,
                amount=50, balance_after=credit.balance_before + 50)
            self.assertEqual(period_revenue(credit.created_at, timezone.now())['invalid_order_ids'], [order.pk])
            self.assertEqual(period_revenue(payment.paid_at, credit.created_at)['net_units'], 400)
            with self.assertRaises(ValidationError):
                monthly_payment_refund_events(month)
            transaction.set_rollback(True)
        self.assertEqual(list(payment.allocations.order_by('pk').values_list('refunded_amount', 'lot__remaining')),
                         [(1, 1), (499, 499), (0, 0), (0, 0)])
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '混合加购退款结案'}, format='json'))
        self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        reopened = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            **case_body, 'client_request_id': 'mixed-addon-later-case',
        }, format='json'))
        second = self.client.post(path, {**body, 'case_id': reopened['id'], 'case_request_id': 'mixed-addon-later-case',
            'request_id': 'mixed-addon-second-refund', 'amount_raw': 3600}, format='json')
        self.assertNotEqual(second.data['code'], 0, second.data)
        self.ok(self.client.post(f'/api/admin/aftersales/{reopened["id"]}/resolve/', {'resolution': '未执行第二笔退款'}, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        confirm_due_consumption()
        for wallet in (buyer, recipient, shop):
            wallet.refresh_from_db()
        self.assertEqual((buyer.balance, recipient.balance, shop.balance), (500, 4615, 185))
        addon = payment.settlements.get()
        self.assertEqual((addon.income_transaction.amount, addon.shop_income_transaction.amount), (3220, 80))
        consumed = OrderAddonConsumption.objects.get(payment=payment)
        self.assertEqual((consumed.paid_units, consumed.refunded_units, consumed.principal_units,
                          consumed.refunded_principal_units), (400, 50, 380, 50))
        cutoff = timezone.now() + timedelta(seconds=1)
        self.assertEqual(_verified_addon_costs([payment], payment.paid_at, cutoff),
                         {'provider': 322, 'gift_compensation': 20})
        self.assertEqual(period_revenue(payment.paid_at, cutoff)['net_units'], 350)
        events = [event['amount_fen'] for event in monthly_payment_refund_events(month) if event['origin'] == 'ADDON']
        self.assertEqual(events, [400, -50])

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def test_precise_mixed_addon_refunds_all_original_sources_across_case_rounds(self):
        self._verify_mixed_addon_across_case_rounds()

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def test_selected_principal_main_and_mixed_addon_keep_separate_refund_basis(self):
        self._verify_mixed_addon_across_case_rounds(selected_main=True)

    def _verify_mixed_addon_across_case_rounds(self, *, selected_main=False):
        from rest_framework.exceptions import ValidationError
        from console.payroll_refund_performance import monthly_payment_refund_events
        from console.roi_period import _verified_addon_costs, period_revenue, service_payment_cost
        from orders.addon_payment import verify_receipt
        from orders.models import OrderAddonConsumption
        from orders.platform_service_fee_period import fee_period
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, payment, buyer, recipient, shop, payment_path, paid = self._buy_precise_addon(
            mixed=True, selected_main=selected_main)
        path = f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
        episodes = [
            (500, [('PREPAID', 1), ('PREPAID', 499)], 50, 0),
            (3400, [('PREPAID', 3300), ('GIFT', 100)], 322, 18),
            (100, [('COMPENSATION', 100)], 0, 10),
        ]
        receipts = []
        for index, (amount, sources, addon, main) in enumerate(episodes, 1):
            self.login(self.admin)
            case_key = f'mixed-full-refund-case-{index}'
            case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order.pk, 'reason': '核对原批次退款与本人承担', 'addon_payment_id': payment.pk,
                'affected_provider_account_ids': [payment.intent.provider_id],
                'affected_segment_ids': [payment.intent.segment_id], 'client_request_id': case_key,
            }, format='json'))
            proposal = self.ok(self.client.post(path, {
                'case_id': case['id'], 'case_request_id': case_key, 'request_id': f'mixed-full-refund-{index}',
                'create_only': True, 'coin_units_per_coin': 100, 'amount_raw': amount,
                'explanation': '同意沿原批次退款并由原陪玩承担',
            }, format='json'))
            self.assertEqual([(entry['kind'], entry['amount_raw']) for entry in proposal['refund_sources']], sources)
            decide = f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
            for user in (self.boss, self.provider):
                self.login(user)
                self.ok(self.client.post(decide, {'accepted': True}, format='json'))
            self.login(self.admin)
            execute = f'{path}{proposal["id"]}/execute/'
            posted = self.ok(self.client.post(execute, {}, format='json'))['execution_receipt']
            self.assertEqual((posted['wallet_amount'], posted['wallet_coin_units_per_coin']), (amount, 100))
            record = payment.refund_records.get(pk=posted['refund_id'])
            self.assertEqual((record.addon_pending_deduction, record.main_pending_deduction,
                              record.wallet_deduction, record.deposit_deduction), (addon, main, 0, 0))
            if main:
                parts = record.proposal.participants.get().main_segment_deductions
                self.assertEqual(list(parts.values_list('segment_id', 'amount')),
                                 [(payment.intent.segment_id, main)])
            receipts.append((execute, posted))
            self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {
                'resolution': '该轮原批次退款已完成',
            }, format='json'))
        verify_receipt(payment)
        self.assertEqual(list(payment.allocations.order_by('pk').values_list('refunded_amount', 'lot__remaining')),
                         [(1, 1), (3799, 3799), (100, 100), (100, 100)])
        for execute, receipt in receipts:
            self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        read_original = (f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/'
                         f'refund-proposals/{payment.refund_records.order_by("pk").first().proposal_id}/')
        self.login(self.provider)
        detail = self.ok(self.client.get(read_original))
        self.assertEqual((detail['provider_income_retained_raw'], detail['coin_units_per_coin']), (3220, 100))
        with transaction.atomic():
            payment.allocations.filter(kind='GIFT').update(refunded_amount=99)
            self.assertEqual(self.client.get(read_original).status_code, 409)
            self.login(self.admin)
            self.assertNotEqual(self.client.post(receipts[0][0], {}, format='json').data['code'], 0)
            transaction.set_rollback(True)
        with transaction.atomic():
            part = payment.refund_records.get(pk=receipts[1][1]['refund_id'])
            part.proposal.participants.get().main_segment_deductions.update(amount=19)
            self.assertNotEqual(self.client.post(receipts[1][0], {}, format='json').data['code'], 0)
            transaction.set_rollback(True)
        self.login(self.boss)
        self.assertEqual(self.ok(self.client.post(payment_path, {}, format='json')), paid)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        for wallet in (buyer, recipient, shop):
            wallet.refresh_from_db()
        self.assertEqual((buyer.balance, recipient.balance, shop.balance), (4000, 1115, 385))
        addon = payment.settlements.get()
        self.assertEqual((addon.amount, addon.income_transaction_id, addon.shop_income_transaction_id), (0, None, None))
        consumption = OrderAddonConsumption.objects.get(payment=payment)
        self.assertEqual((consumption.paid_units, consumption.refunded_units,
                          consumption.principal_units, consumption.refunded_principal_units), (400, 400, 380, 380))
        cutoff = timezone.now() + timedelta(seconds=1)
        self.assertEqual(_verified_addon_costs([payment], payment.paid_at, cutoff),
                         {'provider': -28, 'gift_compensation': 0})
        self.assertEqual(period_revenue(payment.paid_at, cutoff)['net_units'], 0)
        original_month = timezone.localdate().replace(day=1)
        events = monthly_payment_refund_events(original_month)
        self.assertEqual([event['amount_fen'] for event in events if event['origin'] == 'ADDON'], [400, -50, -340, -10])
        main_paid_at = order.transactions.get(tx_type='PAY').created_at
        known_cost = {'provider': 1115, 'coin_units_per_coin': 100, 'referral': 0, 'gift_compensation': 0}
        self.assertEqual(service_payment_cost(order, main_paid_at, cutoff), known_cost)
        original_fees = fee_period(original_month)
        self.assertEqual((original_fees['status'], original_fees['net_coin_hundredths']), ('VERIFIED', 15))
        with transaction.atomic():
            orphan = Transaction.objects.create(wallet=buyer, amount=100, coin_units_per_coin=100,
                balance_before=buyer.balance, balance_after=buyer.balance + 100, tx_type='REFUND',
                remark=f'订单 {order.order_no} 加购退款')
            next_month = (timezone.localdate().replace(day=1) + timedelta(days=32)).replace(day=1)
            posted_at = orphan.created_at + (next_month + timedelta(days=1) - timezone.localdate())
            Transaction.objects.filter(pk=orphan.pk).update(created_at=posted_at)
            by_period = period_revenue(posted_at, posted_at + timedelta(seconds=1))
            self.assertEqual(by_period['invalid_order_ids'], [order.pk])
            self.assertEqual(period_revenue(payment.paid_at, cutoff)['invalid_order_ids'], [])
            self.assertEqual(service_payment_cost(order, main_paid_at, cutoff), known_cost)
            self.assertIsNone(service_payment_cost(order, posted_at, posted_at + timedelta(seconds=1)))
            self.assertEqual(fee_period(original_month), original_fees)
            later_fees = fee_period(next_month)
            self.assertEqual((later_fees['status'], later_fees['pending_refund_order_ids']), ('REVIEW', [order.pk]))
            self.assertEqual(monthly_payment_refund_events(original_month, cutoff=cutoff), events)
            self.assertEqual(monthly_payment_refund_events(next_month, cutoff=posted_at - timedelta(seconds=1)), [])
            with self.assertRaises(ValidationError):
                monthly_payment_refund_events(next_month, cutoff=posted_at)
            self.login(self.admin)
            self.assertNotEqual(self.client.post(receipts[0][0], {}, format='json').data['code'], 0)
            transaction.set_rollback(True)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def test_precise_mixed_addon_wallet_pays_exact_remainder_after_its_old_refund(self):
        self._exercise_precise_mixed_addon_refund(use_deposit=False)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
         REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_precise_mixed_addon_cash_deposit_pays_exact_tail_after_its_old_refund(self):
        self._exercise_precise_mixed_addon_refund(use_deposit=True)

    def _exercise_precise_mixed_addon_refund(self, *, use_deposit):
        from rest_framework.exceptions import ValidationError
        from console.deposit_addon_clearance import addon_clearance
        from console.payroll_refund_performance import monthly_payment_refund_events
        from console.roi_period import period_revenue, service_payment_cost
        from orders.models import OrderAddonConsumption
        from orders.platform_service_fee_period import fee_period
        from stores.db import transaction
        from wallet.models import CashDepositTopup
        from wallet.settlement_display import REVIEW, SETTLED, order_settlement_status, precise_order_income, precise_report_income

        self.authorize_platform_service_fee_store()
        order, payment, buyer, recipient, shop, _, _ = self._buy_precise_addon(
            mixed=True, addon_price=2100, with_cash_receipt=use_deposit)
        shop_before = Wallet.objects.get(pk=shop.pk).balance
        path = f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'

        def approve(amount, episode):
            self.login(self.admin)
            key = f'mixed-wallet-case-{episode}'
            case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order.pk, 'reason': '核对原加购与本人待结', 'addon_payment_id': payment.pk,
                'affected_provider_account_ids': [payment.intent.provider_id],
                'affected_segment_ids': [payment.intent.segment_id], 'client_request_id': key,
            }, format='json'))
            proposal = self.ok(self.client.post(path, {
                'case_id': case['id'], 'case_request_id': key, 'request_id': f'mixed-wallet-terms-{episode}',
                'create_only': True, 'coin_units_per_coin': 100, 'amount_raw': amount,
                'explanation': '核对按原批次退款与本人承担',
            }, format='json'))
            decide = f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
            self.login(self.boss)
            self.ok(self.client.post(decide, {'accepted': True}, format='json'))
            self.login(self.provider)
            decision = {'accepted': True}
            if use_deposit and episode == 2:
                details = self.ok(self.client.get(decide))
                self.assertEqual(details['participants'][0].get('wallet_or_deposit_deduction_raw'), 75)
                self.assertEqual(self.client.post(decide, decision, format='json').status_code, 409)
                self.assertEqual(self.client.post(decide, {**decision, 'cash_deposit_consent_token': '0' * 64},
                                                  format='json').status_code, 409)
                decision['cash_deposit_consent_token'] = details['cash_deposit_consent_token']
            self.ok(self.client.post(decide, decision, format='json'))
            self.login(self.admin)
            return case, proposal, f'{path}{proposal["id"]}/execute/'

        case, _, first_path = approve(500, 1)
        first = self.ok(self.client.post(first_path, {}, format='json'))['execution_receipt']
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                                 {'resolution': '已办理首轮本金退款'}, format='json'))
        self.assertIsNone(payment.refund_records.get(pk=first['refund_id']).proposal.precise_pending_plan)
        case, proposal, final_path = approve(20500, 2)
        self.assertEqual([(row['kind'], row['amount_raw']) for row in proposal['refund_sources']],
                         [('PREPAID', 20300), ('GIFT', 100), ('COMPENSATION', 100)])
        participant = proposal['participants'][0]
        shortfall = 'wallet_or_deposit_deduction_raw' if use_deposit else 'wallet_deduction_raw'
        self.assertEqual((participant['addon_pending_deduction_raw'], participant['main_pending_deduction_raw'],
                          participant[shortfall]), (19030, 1395, 75))
        for amount in ((74,) if use_deposit else (74, 1)):
            self.ok(self.client.post(f'/api/admin/wallets/{recipient.pk}/adjust/', {
                'amount': amount, 'coin_units_per_coin': 100, 'remark': '隔离陪玩本人的可用余额',
                'client_request_id': f'mixed-wallet-credit-{amount}',
            }, format='json'))
            if amount == 74 and not use_deposit:
                rejected = self.client.post(final_path, {}, format='json')
                self.assertNotEqual(rejected.data['code'], 0)
                self.assertEqual(payment.refund_records.count(), 1)
                self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 500)
                self.assertEqual(Wallet.objects.get(pk=recipient.pk).balance, 74)
        if use_deposit:
            source = CashDepositTopup.objects.get(profile=self.provider.escort_profile).platform_transaction
            with transaction.atomic():
                Transaction.objects.filter(pk=source.pk).update(deposit_business_cycle=source.deposit_business_cycle + 1)
                rejected = self.client.post(final_path, {}, format='json')
                self.assertNotEqual(rejected.data['code'], 0)
                self.assertEqual(payment.refund_records.count(), 1)
                self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 500)
                self.assertEqual(Wallet.objects.get(pk=recipient.pk).balance, 74)
                self.assertEqual(Wallet.objects.get(pk=shop.pk).balance, shop_before)
                transaction.set_rollback(True)
        posted = self.ok(self.client.post(final_path, {}, format='json'))['execution_receipt']
        refund = payment.refund_records.get(pk=posted['refund_id'])
        debit = refund.provider_transaction
        wallet_amount = 74 if use_deposit else 75
        self.assertEqual((posted['wallet_amount'], debit.amount, debit.coin_units_per_coin,
                          debit.balance_before, debit.balance_after, debit.wallet_id),
                         (20500, -wallet_amount, 100, wallet_amount, 0, recipient.pk))
        self.assertEqual((refund.addon_pending_deduction, refund.main_pending_deduction,
                          refund.wallet_deduction, refund.deposit_deduction),
                         (1903, 139, 7, 1) if use_deposit else (1903, 139, 8, 0))
        if use_deposit:
            gap = refund.deposit_deficits.get()
            self.assertEqual((gap.amount_hundredths, gap.remaining_hundredths, gap.source_store_transaction.amount), (1, 1, -1))
            self.assertEqual(gap.profile.deposit_paid_hundredths, shop_before - 1)
            self.assertEqual(Wallet.objects.get(pk=shop.pk).balance, shop_before - 1)
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                                 {'resolution': '已退清原支付'}, format='json'))
        self.assertEqual(self.ok(self.client.post(first_path, {}, format='json'))['execution_receipt'], first)
        self.assertEqual(self.ok(self.client.post(final_path, {}, format='json'))['execution_receipt'], posted)
        with transaction.atomic():
            Transaction.objects.filter(pk=debit.pk).update(coin_units_per_coin=10)
            self.assertNotEqual(self.client.post(final_path, {}, format='json').data['code'], 0)
            transaction.set_rollback(True)

        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/',
                                 {'completion_image': flow.screenshot()}, format='multipart'))
        report = self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        report.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(order_settlement_status(order), SETTLED)
        self.assertEqual(precise_order_income(order), {'coin_units_per_coin': 100, 'provider_income': 0, 'shop_income': 1575})
        self.assertEqual(precise_report_income(report), {'coin_units_per_coin': 100,
                         'expected_income': 0, 'posted_income': 0, 'posted_at': order.settled_at})
        settled = payment.settlements.get()
        self.assertEqual((settled.amount, settled.income_transaction_id, settled.shop_income_transaction.amount),
                         (0, None, 75))
        self.assertEqual(order.precise_settlement.shop_transaction.amount, 1500)
        settled_share = order.precise_settlement.shares.get()
        self.assertEqual((settled_share.zero_addon_refund_id, settled_share.income_transaction_id), (refund.pk, None))
        self.assertEqual(Wallet.objects.get(pk=shop.pk).balance, shop_before + 1575 - int(use_deposit))
        self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 21000)
        self.assertEqual(Wallet.objects.get(pk=recipient.pk).balance, 0)
        self.assertEqual(OrderAddonConsumption.objects.get(payment=payment).awarded_points, 0)
        self.assertEqual(order.platform_service_fees.get(payment=payment.buyer_transaction).fee_coin_hundredths, 0)
        start = order.transactions.get(tx_type='PAY').created_at
        self.assertEqual(service_payment_cost(order, start, timezone.now() + timedelta(seconds=1)),
                         {'provider': -75, 'coin_units_per_coin': 100, 'referral': 0, 'gift_compensation': 0})
        clearance = addon_clearance(self.provider.escort_profile, recipient)
        self.assertFalse(clearance['needs_review'])
        self.assertIn(debit.created_at, clearance['timestamps'])
        with transaction.atomic():
            Transaction.objects.filter(pk=settled.shop_income_transaction_id).update(created_at=payment.paid_at)
            self.assertEqual(order_settlement_status(Order.objects.get(pk=order.pk)), REVIEW)
            transaction.set_rollback(True)
        self.login(self.admin)
        self.assertEqual(self.ok(self.client.post(final_path, {}, format='json'))['execution_receipt'], posted)
        with transaction.atomic():
            original_case = refund.proposal.case
            late_closure = order.settled_at + timedelta(seconds=1)
            history = [dict(entry, resolved_at=late_closure.isoformat())
                       if entry.get('status') == 'RESOLVED' and entry.get('client_request_id') == refund.proposal.case_request_id
                       else entry for entry in original_case.history]
            type(original_case).objects.filter(pk=original_case.pk).update(resolved_at=late_closure, history=history)
            self.assertNotEqual(self.client.post(final_path, {}, format='json').data['code'], 0)
            transaction.set_rollback(True)
        with transaction.atomic():
            type(settled_share).objects.filter(pk=settled_share.pk).update(zero_addon_refund_id=first['refund_id'])
            self.assertNotEqual(self.client.post(final_path, {}, format='json').data['code'], 0)
            transaction.set_rollback(True)
        with transaction.atomic():
            orphan = Transaction.objects.create(wallet=recipient, amount=-1, coin_units_per_coin=100,
                balance_before=1, balance_after=0, tx_type='REFUND', remark=f'订单 {order.order_no} 加购退款承担')
            self.assertEqual(period_revenue(orphan.created_at, orphan.created_at + timedelta(seconds=1))['invalid_order_ids'],
                             [order.pk])
            with self.assertRaises(ValidationError):
                monthly_payment_refund_events(timezone.localdate(orphan.created_at).replace(day=1))
            self.assertNotEqual(self.client.post(final_path, {}, format='json').data['code'], 0)
            transaction.set_rollback(True)
        if use_deposit:
            cash_tx = gap.source_store_transaction
            with transaction.atomic():
                shifted = refund.proposal.case.resolved_at + timedelta(microseconds=1)
                self.assertLess(shifted, order.settled_at)
                Transaction.objects.filter(pk=cash_tx.pk).update(created_at=shifted)
                type(gap).objects.filter(pk=gap.pk).update(created_at=shifted)
                self.assertNotEqual(self.client.post(final_path, {}, format='json').data['code'], 0)
                transaction.set_rollback(True)
            with transaction.atomic():
                Transaction.objects.filter(pk=cash_tx.pk).update(coin_units_per_coin=10)
                self.assertNotEqual(self.client.post(final_path, {}, format='json').data['code'], 0)
                self.assertEqual(order_settlement_status(Order.objects.get(pk=order.pk)), REVIEW)
                transaction.set_rollback(True)
            original_month = timezone.localdate(order.settled_at).replace(day=1)
            original_fees = fee_period(original_month)
            self.assertEqual((original_fees['status'], original_fees['net_coin_hundredths']), ('VERIFIED', 15))
            with transaction.atomic():
                next_month = (original_month + timedelta(days=32)).replace(day=1)
                base_at = timezone.now()
                posted_at = base_at + (next_month + timedelta(days=1) - timezone.localdate(base_at))
                with patch('django.utils.timezone.now', return_value=posted_at):
                    orphan = Transaction.objects.create(wallet=shop, order=order, amount=-1, coin_units_per_coin=100,
                        balance_before=1, balance_after=0, tx_type='DEPOSIT_INCOME',
                        deposit_owner_id=gap.account_id, deposit_business_cycle=gap.account_business_cycle,
                        remark=cash_tx.remark)
                self.assertEqual(orphan.created_at, posted_at)
                self.assertEqual(orphan.fund_entry.occurred_at, posted_at)
                self.assertEqual(period_revenue(posted_at, posted_at + timedelta(seconds=1))['invalid_order_ids'], [order.pk])
                self.assertEqual(fee_period(original_month), original_fees)
                month = fee_period(next_month)
                self.assertEqual((month['status'], month['pending_refund_order_ids']), ('REVIEW', [order.pk]))
                with self.assertRaises(ValidationError):
                    monthly_payment_refund_events(next_month)
                self.assertNotEqual(self.client.post(final_path, {}, format='json').data['code'], 0)
                transaction.set_rollback(True)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def test_precise_main_and_addon_each_accrue_on_their_own_payment(self):
        from orders.models import PlatformServiceFeeAccrual
        from stores.db import transaction

        license_ = self.authorize_platform_service_fee_store()
        order, payment, _, _, _, _, _ = self._buy_precise_addon(addon_price=900)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(confirm_due_consumption(), 0)
        settlement = payment.settlements.get()
        fees = list(PlatformServiceFeeAccrual.objects.filter(order=order).order_by('payment_id'))
        self.assertEqual([(fee.payment_id, fee.original_coin_hundredths, fee.fee_coin_hundredths)
                          for fee in fees], [(order.transactions.get(tx_type='PAY').pk, 1500, 15),
                                            (payment.buyer_transaction_id, 9000, 90)])
        self.assertEqual([fee.license_reference for fee in fees], [str(license_.pk)] * 2)
        self.assertEqual([fee.addon_settlement_id for fee in fees], [None, settlement.pk])
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        data = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
        self.assertEqual((data['original_coins'], data['fee_coins'], data['fee_coin_hundredths']), (105, 1, 105))
        self.assertEqual([row['fee_coins'] for row in data['items']], [0, 0])
        for fee in fees:
            with transaction.atomic():
                PlatformServiceFeeAccrual.objects.filter(pk=fee.pk).delete()
                missing = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
                self.assertEqual((missing['status'], missing['fee_coins']), ('REVIEW', None), missing)
                transaction.set_rollback(True)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def test_precise_main_with_two_addons_accrues_each_original_payment(self):
        from orders.models import OrderAddonConsumption
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, first, buyer, recipient, shop, first_path, first_receipt = self._buy_precise_addon()
        second, second_path, second_receipt = self._buy_second_precise_addon(order, first, buyer)
        self.assertEqual(self.ok(self.client.post(first_path, {}, format='json')), first_receipt)
        self.assertEqual(self.ok(self.client.post(second_path, {}, format='json')), second_receipt)
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, 0)
        self.assertFalse(order.platform_service_fees.exists())

        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        first_payout, second_payout = [payment.settlements.get() for payment in (first, second)]
        self.assertEqual((first_payout.amount, second_payout.amount), (930, 1860))
        for wallet in (recipient, shop):
            wallet.refresh_from_db()
        self.assertEqual((recipient.balance, shop.balance), (4185, 315))
        self.assertEqual(OrderAddonConsumption.objects.filter(payment__in=(first, second)).count(), 2)
        self.assertEqual(dict(order.platform_service_fees.values_list('payment_id', 'fee_coin_hundredths')), {
            order.transactions.get(tx_type='PAY').pk: 15, first.buyer_transaction_id: 10, second.buyer_transaction_id: 20,
        })

        self.login(self.provider)
        breakdown = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual(breakdown['totals']['posted_income_raw'], 4185)
        self.assertEqual(sorted(row['posted_income_raw'] for row in breakdown['addon_earnings']), [930, 1860])
        detail = self._platform_service_fee_detail(order)
        self.assertEqual((detail['status'], detail['fee_coin_hundredths'], detail['fee_coins']), ('ACCRUED', 45, 0))
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
        self.assertEqual((period['status'], period['accrued_coin_hundredths']), ('VERIFIED', 45))
        with transaction.atomic():
            Transaction.objects.filter(pk=second_payout.income_transaction_id).update(remark=first_payout.income_transaction.remark)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    def _buy_second_precise_addon(self, order, first, buyer):
        from orders.models import OrderAddonPayment

        amount = first.buyer_transaction.amount * -2
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/wallets/{buyer.pk}/adjust/', {
            'amount': amount, 'coin_units_per_coin': 100, 'balance_kind': 'PREPAID',
            'remark': '第二笔加购的独立本金', 'client_request_id': 'precise-second-addon-principal',
        }, format='json'))
        self.login(self.boss)
        path = f'/api/orders/orders/{order.pk}/addons/'
        selection = {'addon_id': first.intent.addon_id, 'provider_account_id': first.intent.provider_id,
                     'unit': 'HOUR', 'quantity': 2, 'configuration_version': 1}
        quote = self.ok(self.client.post(path + 'quote/', selection, format='json'))
        self.assertEqual((quote['amount_raw'], quote['coin_units_per_coin']), (amount, 100))
        intent = self.ok(self.client.post(path + 'intents/', {**selection,
            'request_id': 'second-precise-addon', 'expected_amount': amount, 'coin_units_per_coin': 100,
            'gift_balance_amount': 0, 'compensation_balance_amount': 0,
        }, format='json'))
        self.assertTrue(intent['payment_available'], intent)
        second_path = f'{path}intents/{intent["id"]}/pay/'
        second_receipt = self.ok(self.client.post(second_path, {}, format='json'))
        second = OrderAddonPayment.objects.get(pk=second_receipt['payment_id'])
        self.assertEqual((second.buyer_transaction.amount, second.buyer_transaction.coin_units_per_coin), (-amount, 100))
        self.assertEqual(second.allocations.get().kind, 'PREPAID')
        return second, second_path, second_receipt

    def test_precise_first_partial_addon_refund_stays_with_its_own_payment(self):
        self.exercise_first_precise_multi_addon_refund(price=150)

    def test_precise_aligned_addon_refund_freezes_its_original_pending_plan(self):
        self.exercise_first_precise_multi_addon_refund(price=100)

    def test_precise_addon_refund_accrues_each_payment_under_its_own_license(self):
        self.exercise_first_precise_multi_addon_refund(price=100, renewed_license=True)

    def test_precise_multi_addon_full_refund_is_zero_fee_when_own_pending_covers_it(self):
        self.exercise_first_precise_multi_addon_refund(price=100, commission_rate=0, returned=1000)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def exercise_first_precise_multi_addon_refund(self, *, price, commission_rate=7, returned=400, renewed_license=False):
        from stores.db import transaction

        grants = self.authorize_platform_service_fee_store(renewal_offset=timedelta() if renewed_license else None)
        order, first, buyer, recipient, shop, _, _ = self._buy_precise_addon(commission_rate, addon_price=price)
        if renewed_license:
            initial, renewal = grants
            self.enterContext(self._fee_test_clock(renewal.starts_at + timedelta(minutes=1)))
        second, _, _ = self._buy_second_precise_addon(order, first, buyer)
        original, second_original = price * 10, price * 20
        first_income = original * (100 - commission_rate) // 100
        second_income = second_original * (100 - commission_rate) // 100
        self.login(self.admin)
        case_path = '/api/admin/aftersales/open-negotiation/'
        opening = {
            'order_id': order.pk, 'addon_payment_id': first.pk, 'reason': '第一笔独立加购部分未履约',
            'affected_provider_account_ids': [first.intent.provider_id],
            'affected_segment_ids': [first.intent.segment_id], 'client_request_id': 'first-multi-addon-refund',
        }
        case = self.ok(self.client.post(case_path, opening, format='json'))
        path = f'/api/admin/orders/{order.pk}/addons/payments/{first.pk}/refund-proposals/'
        body = {'case_id': case['id'], 'case_request_id': opening['client_request_id'],
                'request_id': 'first-multi-addon-proposal', 'create_only': True, 'coin_units_per_coin': 100,
                'explanation': '双方确认本笔加购的部分本金返还'}
        # Other pending earnings can cover a shortfall, but this payment
        # can never return more than its own original principal.
        refused = self.client.post(path, {**body, 'amount_raw': original + 100}, format='json')
        self.assertNotEqual(refused.data['code'], 0, refused.data)
        self.assertFalse(first.refund_proposals.exists())
        proposal = self.ok(self.client.post(path, {**body, 'amount_raw': returned}, format='json'))
        self.assertEqual((proposal['amount_raw'], proposal['coin_units_per_coin']), (returned, 100))
        decide = f'/api/orders/orders/{order.pk}/addons/payments/{first.pk}/refund-proposals/{proposal["id"]}/'
        for player in (self.boss, self.provider):
            self.login(player)
            self.ok(self.client.post(decide, {'accepted': True}, format='json'))
        self.login(self.admin)
        execute = f'{path}{proposal["id"]}/execute/'
        receipt = self.ok(self.client.post(execute, {}, format='json'))['execution_receipt']
        self.assertEqual((receipt['wallet_amount'], receipt['coin_units_per_coin']), (returned, 100))
        self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        refund = first.refund_records.get()
        self.assertEqual((refund.addon_pending_deduction, refund.main_pending_deduction,
                          refund.wallet_deduction, refund.deposit_deduction), (returned // 10, 0, 0, 0))
        self.assertEqual(refund.proposal.precise_pending_plan['addon_pending_deduction'], returned)
        self.assertEqual(refund.proposal.precise_pending_plan['main_pending_deduction'], 0)
        self.assertEqual(list(refund.earning_deductions.values_list('payment_id', 'amount')), [(first.pk, returned // 10)])
        self.assertFalse(second.refund_records.exists())
        self.assertFalse(second.allocations.filter(refunded_amount__gt=0).exists())
        self.assertEqual(sum(first.allocations.values_list('refunded_amount', flat=True)), returned)
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, returned)
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '本次协商结案'}, format='json'))
        self.assertEqual(self.ok(self.client.post(case_path, opening, format='json'))['id'], case['id'])

        if renewed_license:
            self.enterContext(self._fee_test_clock(renewal.starts_at + timedelta(minutes=2)))
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual((first.settlements.get().amount, second.settlements.get().amount),
                         (first_income - returned, second_income))
        for wallet in (recipient, shop):
            wallet.refresh_from_db()
        self.assertEqual(recipient.balance + shop.balance + buyer.balance, 1500 + original + second_original)
        detail = self._platform_service_fee_detail(order)
        amounts = {row['payment_id']: row['fee_coin_hundredths'] for row in detail['items']}
        self.assertEqual(amounts, {order.transactions.get(tx_type='PAY').pk: 15,
                                   first.buyer_transaction_id: (original - returned) // 100,
                                   second.buyer_transaction_id: second_original // 100})
        self.assertEqual(order.platform_service_fees.get(payment=first.buyer_transaction).status,
                         'NOT_DUE' if returned == original else 'ACCRUED')
        if renewed_license:
            main, earlier, later = [order.platform_service_fees.get(payment_id=payment_id) for payment_id in (
                order.transactions.get(tx_type='PAY').pk, first.buyer_transaction_id, second.buyer_transaction_id)]
            for fee in (main, earlier):
                self.assertLess(fee.payment.created_at, renewal.starts_at)
                self.assertEqual(fee.license_reference, str(initial.pk))
                self.assertEqual(fee.license_terms['settlement_license']['id'], str(renewal.pk))
            self.assertLessEqual(renewal.starts_at, later.payment.created_at)
            self.assertEqual(later.license_reference, str(renewal.pk))
            self.assertEqual(detail['fee_coin_hundredths'], 41)
            month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
            period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
            self.assertEqual((period['status'], period['accrued_coin_hundredths']), ('VERIFIED', 41))
            with transaction.atomic():
                order.platform_service_fees.filter(pk=earlier.pk).update(license_terms=main.license_terms)
                self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
                transaction.set_rollback(True)
        self.assertFalse(order.platform_service_fees.filter(reversals__isnull=False).exists())
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
        self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', sum(amounts.values())))
        self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        with transaction.atomic():
            refund.earning_deductions.update(payment=second)
            self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))
                              ['execution_receipt'])
            self.assertIsNone(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
                              ['net_coin_hundredths'])
            transaction.set_rollback(True)
        with transaction.atomic():
            Transaction.objects.filter(pk=second.buyer_transaction_id).update(
                created_at=refund.created_at + timedelta(microseconds=1))
            self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))
                              ['execution_receipt'])
            transaction.set_rollback(True)

    def test_two_precise_addons_each_refund_own_pending_and_keep_original_receipts(self):
        self.exercise_precise_addon_refund_sequence()

    def test_precise_multi_addon_retains_receipts_when_one_payment_refunds_again(self):
        self.exercise_precise_addon_refund_sequence(repeat_first=True)

    def test_precise_addon_full_refund_uses_same_person_sibling_pending_at_exact_precision(self):
        self.exercise_precise_addon_cross_refund()

    def test_precise_addon_can_refund_its_remaining_earnings_after_contributing_to_another_payment(self):
        self.exercise_precise_addon_cross_refund(later_amounts=(2600,))

    def test_precise_addon_can_refund_again_after_contributing_to_another_payment(self):
        self.exercise_precise_addon_cross_refund(later_amounts=(1900, 700))

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def exercise_precise_addon_cross_refund(self, *, later_amounts=()):
        from console.deposit_addon_clearance import addon_clearance
        from orders.models import OrderAddonConsumption, OrderAddonRefundProposal
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, first, buyer, recipient, shop, _, _ = self._buy_precise_addon(addon_price=150)
        second, _, _ = self._buy_second_precise_addon(order, first, buyer)
        self.login(self.admin)
        case_key = 'precise-cross-addon-full-return'
        case_path = '/api/admin/aftersales/open-negotiation/'
        opening = {
            'order_id': order.pk, 'addon_payment_id': first.pk, 'reason': '原加购完整退款',
            'affected_provider_account_ids': [first.intent.provider_id],
            'affected_segment_ids': [first.intent.segment_id],
        }
        path = f'/api/admin/orders/{order.pk}/addons/payments/{first.pk}/refund-proposals/'
        old_key = 'precise-cross-addon-rejected-return'
        old_case = self.ok(self.client.post(case_path, {**opening, 'client_request_id': old_key}, format='json'))
        abandoned = self.ok(self.client.post(path, {
            'case_id': old_case['id'], 'case_request_id': old_key, 'request_id': f'{old_key}-plan',
            'create_only': True, 'coin_units_per_coin': 100, 'amount_raw': 400, 'explanation': '原部分退的方案',
        }, format='json'))
        self.login(self.boss)
        old_decision = f'/api/orders/orders/{order.pk}/addons/payments/{first.pk}/refund-proposals/{abandoned["id"]}/'
        self.ok(self.client.post(old_decision, {'accepted': False}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/aftersales/{old_case["id"]}/resolve/', {'resolution': '原方案未同意'}, format='json'))
        case = self.ok(self.client.post(case_path, {**opening, 'client_request_id': case_key}, format='json'))
        proposal = self.ok(self.client.post(path, {
            'case_id': case['id'], 'case_request_id': case_key, 'request_id': 'precise-cross-addon-plan',
            'create_only': True, 'coin_units_per_coin': 100, 'amount_raw': 1500,
            'explanation': '本人两笔加购待结承担原加购全额退款',
        }, format='json'))
        decision = f'/api/orders/orders/{order.pk}/addons/payments/{first.pk}/refund-proposals/{proposal["id"]}/'
        self.assertEqual({row['payment_id']: row['amount_raw']
                          for row in proposal['participants'][0]['addon_deductions']}, {first.pk: 1395, second.pk: 105})
        saved = OrderAddonRefundProposal.objects.get(pk=proposal['id'])
        with transaction.atomic():
            altered = {**saved.precise_pending_plan,
                       'addon_deductions': [[first.pk, first.intent.segment_id, 1390],
                                           [second.pk, second.intent.segment_id, 110]]}
            OrderAddonRefundProposal.objects.filter(pk=saved.pk).update(precise_pending_plan=altered)
            self.login(self.boss)
            self.assertNotEqual(self.client.post(decision, {'accepted': True}, format='json').data['code'], 0)
            self.assertIsNone(saved.decisions.get(role='BOSS').accepted)
            transaction.set_rollback(True)
        for actor in (self.boss, self.provider):
            self.login(actor)
            self.ok(self.client.post(decision, {'accepted': True}, format='json'))
        self.login(self.admin)
        execute = f'{path}{proposal["id"]}/execute/'
        posted = self.ok(self.client.post(execute, {}, format='json'))
        receipt = posted['execution_receipt']
        self.assertEqual((receipt['wallet_amount'], receipt['coin_units_per_coin']), (1500, 100))
        refund = first.refund_records.get()
        stored = refund.earning_deductions.order_by('payment_id')
        self.assertEqual(list(stored.values_list('payment_id', 'amount', 'coin_units_per_coin')), [
            (first.pk, 1395, 100), (second.pk, 105, 100),
        ])
        self.assertEqual({row['payment_id']: row['amount_raw']
                          for row in posted['participants'][0]['addon_deductions']}, {first.pk: 1395, second.pk: 105})
        self.assertEqual((refund.main_pending_deduction, refund.wallet_deduction, refund.deposit_deduction), (0, 0, 0))
        self.assertFalse(second.refund_records.exists())
        self.assertFalse(second.allocations.filter(refunded_amount__gt=0).exists())
        self.assertEqual(sum(first.allocations.values_list('refunded_amount', flat=True)), 1500)
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '原加购全退完成'}, format='json'))
        later_receipts = []
        later_return = 0
        for index, amount in enumerate(later_amounts):
            later_key = f'precise-sibling-own-return-{index}'
            pending = 2685 - later_return
            later_case = self.ok(self.client.post(case_path, {**opening, 'addon_payment_id': second.pk,
                'client_request_id': later_key}, format='json'))
            later_path = f'/api/admin/orders/{order.pk}/addons/payments/{second.pk}/refund-proposals/'
            later_body = {'case_id': later_case['id'], 'case_request_id': later_key, 'request_id': f'{later_key}-plan',
                'create_only': True, 'coin_units_per_coin': 100, 'amount_raw': (pending // 100 + 1) * 100,
                'explanation': '剩余待结中返原本金'}
            self.assertNotEqual(self.client.post(later_path, later_body, format='json').data['code'], 0)
            self.assertEqual(second.refund_proposals.count(), index)
            later = self.ok(self.client.post(later_path, {**later_body, 'amount_raw': amount}, format='json'))
            self.assertEqual((later['provider_income_raw'], later['provider_income_retained_raw']), (pending, pending - amount))
            later_decision = f'/api/orders/orders/{order.pk}/addons/payments/{second.pk}/refund-proposals/{later["id"]}/'
            for actor in (self.boss, self.provider):
                self.login(actor)
                self.ok(self.client.post(later_decision, {'accepted': True}, format='json'))
            self.login(self.admin)
            later_execute = f'{later_path}{later["id"]}/execute/'
            later_receipt = self.ok(self.client.post(later_execute, {}, format='json'))['execution_receipt']
            later_receipts.append((later_execute, later_receipt))
            self.assertEqual(later_receipt['wallet_amount'], amount)
            later_refund = second.refund_records.get(proposal_id=later['id'])
            self.assertEqual(later_refund.proposal.precise_pending_plan['prior_cross_deduction_id'], stored.get(payment=second).pk)
            self.assertEqual(list(later_refund.earning_deductions.values_list('payment_id', 'amount', 'coin_units_per_coin')),
                             [(second.pk, amount, 100)])
            later_return += amount
            self.assertEqual(sum(second.allocations.values_list('refunded_amount', flat=True)), later_return)
            self.ok(self.client.post(f'/api/admin/aftersales/{later_case["id"]}/resolve/',
                                     {'resolution': '本笔加购结案'}, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        for wallet in (buyer, recipient, shop):
            wallet.refresh_from_db()
        self.assertEqual((buyer.balance, recipient.balance, shop.balance), (1500 + later_return, 4080 - later_return, 420))
        sibling = second.settlements.get()
        self.assertEqual((first.settlements.get().amount, sibling.amount), (0, 2685 - later_return))
        if later_receipts:
            from console.roi_period import _verified_addon_costs

            costs = _verified_addon_costs([first, second], first.buyer_transaction.created_at,
                                          order.settled_at + timedelta(seconds=1), provider_units=100)
            self.assertEqual(costs, {'provider': 2685 - later_return, 'gift_compensation': 0})
        clearance = addon_clearance(self.provider.escort_profile, recipient)
        self.assertEqual((clearance['pending'], clearance['income_transaction_ids'], clearance['needs_review']),
                         (0, [sibling.income_transaction_id], False))
        self.assertEqual(list(OrderAddonConsumption.objects.filter(payment__in=(first, second))
                              .order_by('payment_id').values_list('refunded_units', flat=True)), [150, later_return // 10])
        self.login(self.provider)
        breakdown = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual(breakdown['totals']['posted_income_raw'], 4080 - later_return)
        self.assertEqual(sorted(row['posted_income_raw'] for row in breakdown['addon_earnings']), [0, 2685 - later_return])
        detail = self._platform_service_fee_detail(order)
        self.assertEqual({row['payment_id']: row['fee_coin_hundredths'] for row in detail['items']}, {
            order.transactions.get(tx_type='PAY').pk: 15, first.buyer_transaction_id: 0,
            second.buyer_transaction_id: 30 - later_return // 100,
        })
        self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        plans = {row['id']: row for row in self.ok(self.client.get(path))}
        self.assertEqual(plans[proposal['id']]['execution_receipt'], receipt)
        self.assertEqual((plans[abandoned['id']]['status'], plans[abandoned['id']]['amount_raw'],
                          plans[abandoned['id']]['provider_income_raw']), ('REJECTED', 400, None))
        for later_execute, later_receipt in later_receipts:
            self.assertEqual(self.ok(self.client.post(later_execute, {}, format='json'))['execution_receipt'], later_receipt)
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        self.assertEqual(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
                         ['net_coin_hundredths'], 45 - later_return // 100)
        with transaction.atomic():
            stored.filter(payment=second).update(coin_units_per_coin=10)
            receipt_path = execute.removesuffix('execute/') + 'execution-receipt/'
            self.assertIsNone(self.ok(self.client.get(receipt_path))['execution_receipt'])
            self.assertIsNone(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
                              ['net_coin_hundredths'])
            for later_execute, _ in later_receipts:
                later_receipt_path = later_execute.removesuffix('execute/') + 'execution-receipt/'
                self.assertIsNone(self.ok(self.client.get(later_receipt_path))['execution_receipt'])
            transaction.set_rollback(True)
        if later_receipts:
            with transaction.atomic():
                second.refund_records.order_by('pk').last().earning_deductions.update(coin_units_per_coin=10)
                later_receipt_path = later_receipts[-1][0].removesuffix('execute/') + 'execution-receipt/'
                self.assertEqual(self.ok(self.client.get(receipt_path))['execution_receipt'], receipt)
                self.assertIsNone(self.ok(self.client.get(later_receipt_path))['execution_receipt'])
                self.assertIsNone(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
                                  ['net_coin_hundredths'])
                transaction.set_rollback(True)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def exercise_precise_addon_refund_sequence(self, *, repeat_first=False):
        from orders.models import AfterSale, OrderAddonConsumption
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, first, buyer, recipient, shop, _, _ = self._buy_precise_addon(addon_price=150)
        second, _, _ = self._buy_second_precise_addon(order, first, buyer)
        case_path = '/api/admin/aftersales/open-negotiation/'

        def opening(payment, key):
            return {'order_id': order.pk, 'addon_payment_id': payment.pk, 'reason': '独立加购部分退款',
                    'affected_provider_account_ids': [payment.intent.provider_id],
                    'affected_segment_ids': [payment.intent.segment_id], 'client_request_id': key}

        def post_refund(payment, amount, key, *, too_much=None):
            self.login(self.admin)
            case = self.ok(self.client.post(case_path, opening(payment, key), format='json'))
            path = f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
            request = {
                'case_id': case['id'], 'case_request_id': key, 'request_id': f'{key}-proposal',
                'create_only': True, 'coin_units_per_coin': 100, 'amount_raw': amount,
                'explanation': '双方确认从原加购实退',
            }
            if too_much:
                refused = self.client.post(path, {**request, 'amount_raw': too_much}, format='json')
                self.assertNotEqual(refused.data['code'], 0, refused.data)
            proposal = self.ok(self.client.post(path, request, format='json'))
            decision = f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
            for actor in (self.boss, self.provider):
                self.login(actor)
                self.ok(self.client.post(decision, {'accepted': True}, format='json'))
            self.login(self.admin)
            execute = f'{path}{proposal["id"]}/execute/'
            receipt = self.ok(self.client.post(execute, {}, format='json'))['execution_receipt']
            self.assertEqual((receipt['wallet_amount'], receipt['coin_units_per_coin']), (amount, 100))
            refund = payment.refund_records.get(proposal_id=proposal['id'])
            self.assertEqual(list(refund.earning_deductions.values_list('payment_id', 'amount')),
                             [(payment.pk, amount // 10)])
            self.assertEqual(refund.main_pending_deduction + refund.wallet_deduction + refund.deposit_deduction, 0)
            self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '原轮次退款完成'}, format='json'))
            return case, execute, receipt

        case, first_path, first_receipt = post_refund(first, 400, 'precise-multi-first')
        with transaction.atomic():
            saved = AfterSale.objects.get(pk=case['id'])
            AfterSale.objects.filter(pk=saved.pk).update(history=saved.history[:-1])
            blocked = self.client.post(case_path, opening(second, 'missing-first-closure'), format='json')
            self.assertNotEqual(blocked.data['code'], 0, blocked.data)
            transaction.set_rollback(True)
        later, second_path, second_receipt = post_refund(second, 600, 'precise-multi-second')
        self.assertEqual(later['id'], case['id'])
        self.assertNotEqual(later['created_at'], case['created_at'])
        self.assertEqual(self.client.post(case_path, opening(first, 'precise-multi-first'), format='json').status_code, 409)
        self.assertEqual(self.ok(self.client.post(first_path, {}, format='json'))['execution_receipt'], first_receipt)
        extra_return = 0
        if repeat_first:
            extra_return = 300
            _, third_path, third_receipt = post_refund(first, extra_return, 'precise-multi-third', too_much=1000)
            self.assertEqual(list(first.refund_records.order_by('pk').values_list('amount', flat=True)), [40, 30])
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, 1000 + extra_return)

        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        for wallet in (recipient, shop):
            wallet.refresh_from_db()
        self.assertEqual((recipient.balance, shop.balance), (4580 - extra_return, 420))
        self.assertEqual(list(OrderAddonConsumption.objects.filter(payment__in=(first, second))
                              .order_by('payment_id').values_list('refunded_units', flat=True)), [40 + extra_return // 10, 60])
        detail = self._platform_service_fee_detail(order)
        self.assertEqual({row['payment_id']: row['fee_coin_hundredths'] for row in detail['items']}, {
            order.transactions.get(tx_type='PAY').pk: 15, first.buyer_transaction_id: 11 - extra_return // 100,
            second.buyer_transaction_id: 24,
        })
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        report = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
        self.assertEqual((report['status'], report['net_coin_hundredths']), ('VERIFIED', 50 - extra_return // 100))
        self.assertFalse(order.platform_service_fees.filter(reversals__isnull=False).exists())
        self.assertEqual(self.ok(self.client.post(second_path, {}, format='json'))['execution_receipt'], second_receipt)
        if repeat_first:
            self.assertEqual(self.ok(self.client.post(first_path, {}, format='json'))['execution_receipt'], first_receipt)
            self.assertEqual(self.ok(self.client.post(third_path, {}, format='json'))['execution_receipt'], third_receipt)
            return
        receipt_path = second_path.removesuffix('execute/') + 'execution-receipt/'
        with transaction.atomic():
            saved = AfterSale.objects.get(pk=case['id'])
            AfterSale.objects.filter(pk=saved.pk).update(history=[entry for entry in saved.history
                if not (entry.get('status') == 'RESOLVED' and entry.get('client_request_id') == 'precise-multi-first')])
            self.assertIsNone(self.ok(self.client.get(receipt_path))['execution_receipt'])
            self.assertNotEqual(self.client.post(second_path, {}, format='json').data['code'], 0)
            self.assertIsNone(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
                              ['net_coin_hundredths'])
            transaction.set_rollback(True)
        with transaction.atomic():
            first.refund_records.update(created_at=second.refund_records.get().created_at + timedelta(seconds=1))
            self.assertIsNone(self.ok(self.client.get(receipt_path))['execution_receipt'])
            transaction.set_rollback(True)
        with transaction.atomic():
            original_credit = first.refund_records.get().buyer_transaction
            unlinked = Transaction.objects.create(wallet=original_credit.wallet, tx_type=Transaction.TxType.REFUND,
                coin_units_per_coin=100, amount=100, balance_before=1000, balance_after=1100, remark=original_credit.remark)
            Transaction.objects.filter(pk=unlinked.pk).update(created_at=original_credit.created_at)
            self.assertIsNone(self.ok(self.client.get(receipt_path))['execution_receipt'])
            self.assertIsNone(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
                              ['net_coin_hundredths'])
            transaction.set_rollback(True)

    def authorize_platform_service_fee_store(self, **kwargs):
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from stores.context import current_store, resolve_store

        self.store = current_store() or resolve_store()
        return PlatformServiceFeeTests.authorize_store(self, **kwargs)

    def _fee_test_clock(self, instant):
        from common.mysql_test_support import mysql_settlement_time
        from stores.db import transaction

        if transaction.get_connection().vendor == 'mysql':
            return mysql_settlement_time(instant)
        return patch('django.utils.timezone.now', return_value=instant)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def test_precise_addon_fee_uses_actual_refund_before_accrual(self):
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, payment = self._exercise_precise_addon_refund(500)
        addon_fee = order.platform_service_fees.get(payment=payment.buyer_transaction)
        self.assertEqual((addon_fee.original_coin_hundredths, addon_fee.net_original_coin_hundredths,
                          addon_fee.fee_coin_hundredths, addon_fee.status), (1000, 500, 5, 'ACCRUED'))
        data = self._platform_service_fee_detail(order)
        self.assertEqual((data['status'], data['fee_coin_hundredths']), ('ACCRUED', 20))
        refund = payment.refund_records.get()
        credit = refund.buyer_transaction
        path = f'/api/admin/orders/{order.pk}/platform-service-fee/'
        with self.subTest(evidence='refund balance'), transaction.atomic():
            Transaction.objects.filter(pk=credit.pk).update(balance_after=credit.balance_after + 1)
            missing = self.ok(self.client.get(path))
            self.assertEqual((missing['status'], missing['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)
        with self.subTest(evidence='refund and credit time'), transaction.atomic():
            payment.refund_records.update(created_at=order.settled_at + timedelta(seconds=1))
            missing = self.ok(self.client.get(path))
            self.assertEqual((missing['status'], missing['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)
        with self.subTest(evidence='original agreement'), transaction.atomic():
            refund.proposal.decisions.filter(role='PROVIDER').update(accepted=False)
            missing = self.ok(self.client.get(path))
            self.assertEqual((missing['status'], missing['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    @override_settings(**PLATFORM_FEE_SETTLEMENT_SETTINGS)
    def test_precise_addon_fee_is_zero_when_fully_refunded_before_accrual(self):
        self.authorize_platform_service_fee_store()
        order, payment = self._exercise_precise_addon_refund(1000)
        addon_fee = order.platform_service_fees.get(payment=payment.buyer_transaction)
        self.assertEqual((addon_fee.original_coin_hundredths, addon_fee.net_original_coin_hundredths,
                          addon_fee.fee_coin_hundredths, addon_fee.status), (1000, 0, 0, 'NOT_DUE'))
        data = self._platform_service_fee_detail(order)
        self.assertEqual((data['status'], data['fee_coin_hundredths']), ('ACCRUED', 15))

    @override_settings(ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       ORDINARY_SERVICE_FUNDING_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_addon_refund_preserves_original_selected_main_fee(self):
        from stores.db import transaction

        grant = self.authorize_platform_service_fee_store()
        order, addon_payment = self._exercise_precise_addon_refund(300, selected_main=True)
        original = order.transactions.get(tx_type='PAY')
        addon_debit = addon_payment.buyer_transaction
        self.assertEqual(order.funding_terms['payment_id'], original.pk)
        self.assertEqual(
            [(debit.amount, debit.coin_units_per_coin, debit.status) for debit in (original, addon_debit)],
            [(-1500, 100, Transaction.Status.SUCCESS), (-1000, 100, Transaction.Status.SUCCESS)],
        )
        refund = order.addon_refunds.get()
        credit = refund.buyer_transaction
        self.assertEqual(refund.payment_id, addon_payment.pk)
        self.assertEqual((credit.amount, credit.coin_units_per_coin, credit.wallet_id, credit.status),
                         (300, 100, addon_debit.wallet_id, Transaction.Status.SUCCESS))
        self.assertFalse(order.refund_records.exists())
        fees = {row.payment_id: row for row in order.platform_service_fees.all()}
        self.assertEqual(set(fees), {original.pk, addon_debit.pk})
        main, addon = fees[original.pk], fees[addon_debit.pk]
        addon_settlement = addon_payment.settlements.get()
        self.assertEqual((main.addon_settlement_id, main.settled_at), (None, order.settled_at))
        self.assertEqual((addon.addon_settlement_id, addon.settled_at), (addon_settlement.pk, addon_settlement.settled_at))
        self.assertLessEqual(credit.created_at, addon.settled_at)
        for fee, gross, net, retained in ((main, 1500, 1500, 15), (addon, 1000, 700, 7)):
            self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                              fee.fee_coin_hundredths, fee.rate_bps, fee.license_reference, fee.status),
                             (gross, net, retained, 100, str(grant.pk), 'ACCRUED'))
            self.assertFalse(fee.reversals.exists())
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], 22)
        charge_month = timezone.localdate(main.settled_at).replace(day=1)
        self.assertEqual(timezone.localdate(addon.settled_at).replace(day=1), charge_month)
        previous_month = charge_month - timedelta(days=1)
        for month, accrued in ((previous_month, 0), (charge_month, 22)):
            period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/',
                                             {'month': month.strftime('%Y-%m')}))
            self.assertEqual((period['status'], period['accrued_coin_hundredths'],
                              period['reversed_coin_hundredths'], period['net_coin_hundredths']),
                             ('VERIFIED', accrued, 0, accrued))
        with transaction.atomic():
            Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10)
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/',
                                             {'month': charge_month.strftime('%Y-%m')}))
            self.assertEqual((period['status'], period['net_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    def _platform_service_fee_detail(self, order):
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        return self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))

    @override_settings(ORDER_CONTINUATION_REWARD_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_precise_continuation_accrues_on_its_own_original_price(self):
        from orders.models import OrderContinuation, PlatformServiceFeeAccrual
        from orders.tasks import award_continuations
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, _, claim_id = self._prepare_verified_continuation(fixture_wallet_conversion=True)
        claim = OrderContinuation.objects.get(pk=claim_id)
        prior = claim.original_order.platform_service_fees.get()
        renewed = order.platform_service_fees.get()
        self.assertEqual((prior.original_coin_hundredths, prior.fee_coin_hundredths), (10000, 100))
        self.assertEqual((renewed.original_coin_hundredths, renewed.fee_coin_hundredths), (189000, 1890))
        self.assertEqual(renewed.payment_id, order.transactions.get(tx_type='PAY').pk)
        self.assertEqual(award_continuations(), 1)
        self.assertEqual(award_continuations(), 0)
        self.assertEqual(PlatformServiceFeeAccrual.objects.filter(order_id__in=(claim.original_order_id, order.pk)).count(), 2)
        detail = self._platform_service_fee_detail(order)
        self.assertEqual(detail['fee_coin_hundredths'], 1890)
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        with transaction.atomic():
            order.transactions.filter(tx_type='SHOP_INCOME').update(coin_units_per_coin=10)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
            self.assertEqual((period['status'], period['net_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    @override_settings(ORDER_CONTINUATION_REWARD_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_selected_principal_continuation_accrues_against_its_own_payment(self):
        from engagement.selected_funding_precision import verify_sources
        from orders.models import OrderContinuation
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, _, claim_id = self._prepare_verified_continuation(fixture_wallet_conversion=True, selected_principal=True)
        original = OrderContinuation.objects.get(pk=claim_id).original_order
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual(verify_sources(order, payment), {'PREPAID': 189000, 'GIFT': 0, 'COMPENSATION': 0})
        renewed = order.platform_service_fees.get()
        self.assertEqual((renewed.payment_id, renewed.original_coin_hundredths, renewed.net_original_coin_hundredths,
                          renewed.fee_coin_hundredths), (payment.pk, 189000, 189000, 1890))
        self.assertEqual(original.platform_service_fees.get().fee_coin_hundredths, 100)
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], 1890)
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        self.assertEqual(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))['net_coin_hundredths'], 1990)
        with transaction.atomic():
            order.funding_allocations.update(refunded_amount=10)
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            self.assertEqual(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))['status'], 'REVIEW')
            transaction.set_rollback(True)
        with transaction.atomic():
            Order.objects.filter(pk=order.pk).update(funding_terms=None)
            self.assertEqual(self._platform_service_fee_detail(order)['status'], 'REVIEW')
            self.assertEqual(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))['status'], 'REVIEW')
            transaction.set_rollback(True)

    def test_selected_principal_continuation_accounts_for_actual_partial_refund(self):
        self.exercise_selected_principal_continuation_fee()

    def test_selected_principal_continuation_keeps_payment_license_after_partial_refund(self):
        self.exercise_selected_principal_continuation_fee(renewed_license=True)

    @override_settings(ORDER_CONTINUATION_REWARD_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def exercise_selected_principal_continuation_fee(self, *, renewed_license=False):
        from orders.models import OrderContinuation

        grants = self.authorize_platform_service_fee_store(renewal_offset=timedelta() if renewed_license else None)
        order, _, claim_id = self._prepare_verified_continuation(fixture_wallet_conversion=True, before_start=True,
                                                                  selected_principal=True)
        parent = OrderContinuation.objects.get(pk=claim_id).original_order
        prefix = f'/api/orders/orders/{order.pk}/'
        self.login(self.provider)
        self.ok(self.client.post(prefix + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'support:edit']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        provider_id = self.accounts[self.provider.pk].pk
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [provider_id],
            'reason': '隔离续单退款核对', 'client_request_id': 'selected-continuation-case',
        }, format='json'))
        path = f'/api/admin/aftersales/{case["id"]}/'
        query = {'refund_units': 2500, 'coin_units_per_coin': 100}
        preview = self.ok(self.client.get(path + 'negotiation-preview/', query))
        proposal = self.ok(self.client.post(path + 'negotiation-proposal/', {
            **query, 'request_id': 'selected-continuation-terms', 'expected_version': 0, 'explanation': '退款按原续单本金',
            'provider_terms': [{'account_id': provider_id, 'retained_units': preview['provider_terms'][0]['retained_units']}],
        }, format='json'))
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(prefix + 'negotiation-proposal/', {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(path + 'negotiation-execution/', {'proposal_id': proposal['id'],
            'client_request_id': 'selected-continuation-refund'}, format='json'))
        self.assertFalse(order.platform_service_fees.exists())
        refund = order.refund_records.get()
        self.assertEqual((refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin), (2500, 100))
        if renewed_license:
            initial, renewal = grants
            self.enterContext(self._fee_test_clock(renewal.starts_at + timedelta(minutes=1)))
        self.login(self.provider)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                         (189000, 186500, 1865))
        self.assertFalse(fee.reversals.exists())
        parent_fee = parent.platform_service_fees.get()
        self.assertEqual(parent_fee.fee_coin_hundredths, 100)
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], 1865)
        if renewed_license:
            self.assertLess(parent_fee.settled_at, renewal.starts_at)
            self.assertLess(fee.payment.created_at, renewal.starts_at)
            self.assertLessEqual(renewal.starts_at, fee.settled_at)
            self.assertEqual((parent_fee.license_reference, fee.license_reference), (str(initial.pk), str(initial.pk)))
            self.assertEqual(fee.license_terms['settlement_license']['id'], str(renewal.pk))

    def test_vip_continuation_uses_original_split_and_earns_reward_above_threshold(self):
        self.exercise_vip_continuation_fee(price=21000, reward_expected=True)

    def test_vip_continuation_uses_deal_for_reward_below_threshold(self):
        self.exercise_vip_continuation_fee(price=20000, reward_expected=False)

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       ORDER_CONTINUATION_REWARD_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_vip_continuation_partial_refund_preserves_original_split_and_reprices_fee(self):
        self.exercise_vip_partial()

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       ORDER_CONTINUATION_REWARD_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_vip_partial_rule(self):
        self.publish_refund_policy(10000)
        self.exercise_vip_partial()

    def exercise_vip_partial(self):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from orders.models import OrderContinuation, OrderContinuationReward
        from orders.tasks import award_continuations
        from rest_framework.exceptions import ValidationError
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, _, claim_id = self._prepare_verified_continuation(
            fixture_wallet_conversion=True, vip_price=21000, before_start=True)
        claim = OrderContinuation.objects.get(pk=claim_id)
        original_fee = claim.original_order.platform_service_fees.get()
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'support:edit', 'roi:view']
        role.save(update_fields=['permissions'])
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/',
                                 {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        direct_refund = self.client.post(f'/api/admin/orders/{order.pk}/refund/', {
            'reason': '开工后的直接全退', 'client_request_id': 'vip-continuation-direct-refund',
        }, format='json')
        self.assertIn('会员折扣续单须通过协商', direct_refund.data['msg'])
        self.assertFalse(order.refund_records.exists())
        account_id = self.accounts[self.provider.pk].pk
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [account_id],
            'reason': '续单部分服务退款', 'client_request_id': 'vip-continuation-refund-case',
        }, format='json'))
        base = f'/api/admin/aftersales/{case["id"]}/'
        preview_query = {'refund_units': 500, 'coin_units_per_coin': 100}
        denied = self.client.get(base + 'negotiation-preview/', preview_query)
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assertIn('原续单关联待核对', denied.data['msg'])
        self.ok(self.client.post(f'/api/admin/continuations/{claim_id}/', {
            'decision': 'VERIFIED', 'note': '核对原服务与续单', 'client_request_id': 'vip-continuation-refund-review',
        }, format='json'))
        for invalid in ({'verified_at': timezone.now() + timedelta(days=1)}, {'verified_by_id': order.customer_account_id}):
            with transaction.atomic():
                OrderContinuation.objects.filter(pk=claim_id).update(**invalid)
                denied = self.client.get(base + 'negotiation-preview/', preview_query)
                self.assertEqual(denied.status_code, 400, denied.data)
                self.assertIn('原续单关联待核对', denied.data['msg'])
                self.assertFalse(order.refund_records.exists())
                transaction.set_rollback(True)
        preview = self.ok(self.client.get(base + 'negotiation-preview/', preview_query))
        terms = preview['provider_terms'][0]
        self.assertEqual((terms['original_income_units'], terms['burden_units'], terms['retained_units']),
                         (168000, 500, 167500))
        proposal = self.ok(self.client.post(base + 'negotiation-proposal/', {
            'request_id': 'vip-continuation-refund-plan', 'expected_version': 0, 'refund_units': 500,
            'coin_units_per_coin': 100, 'explanation': '保留已完成的续单服务',
            'provider_terms': [{'account_id': account_id, 'retained_units': 167500}],
        }, format='json'))
        execution_path = base + 'negotiation-execution/'
        execution_payload = {'proposal_id': proposal['id'], 'client_request_id': 'vip-continuation-refund-execute'}
        self.assertNotEqual(self.client.post(execution_path, execution_payload, format='json').data['code'], 0)
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        receipt = self.ok(self.client.post(execution_path, execution_payload, format='json'))
        self.assertEqual(self.ok(self.client.post(execution_path, execution_payload, format='json')), receipt)
        self.assertEqual(list(order.point_allocations.values_list('amount', 'refunded_amount')), [(189000, 500)])
        self.login(self.provider)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -189000, 100), ('REFUND', 500, 100), ('INCOME', 167500, 100), ('SHOP_INCOME', 21000, 100)])
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                         (210000, 209500, 2095))
        self.assertEqual(claim.original_order.platform_service_fees.get().pk, original_fee.pk)
        self.assertEqual(claim.original_order.platform_service_fees.get().fee_coin_hundredths, 100)
        self.assertEqual(award_continuations(), 0)
        claim.refresh_from_db()
        self.assertEqual(claim.reward_state, 'INELIGIBLE')
        self.assertFalse(OrderContinuationReward.objects.filter(continuation=claim).exists())
        self.login(self.admin)
        self.assertEqual(self.ok(self.client.get(execution_path, execution_payload)), receipt)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True), patch(
                'orders.referral_refund_lifecycle.admit_wallet_write') as admit:
            self.assertEqual(self.ok(self.client.post(execution_path, execution_payload, format='json')), receipt)
            admit.assert_not_called()
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], 2095)
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        period_path = '/api/admin/orders/platform-service-fees/'
        self.assertEqual(self.ok(self.client.get(period_path, month))['net_coin_hundredths'], 2195)
        refund = order.refund_records.get()
        credit = verify_refund_wallet_event(refund)
        self.assertEqual((credit.amount, credit.coin_units_per_coin), (500, 100))
        start, end = credit.created_at, credit.created_at + timedelta(seconds=1)
        self.assertEqual(period_revenue(start, end)['refunded_units'], 50)
        with transaction.atomic():
            plan = order.precise_settlement
            type(plan).objects.filter(pk=plan.pk).update(vip_discount_terms={**plan.vip_discount_terms, 'signature': 'invalid'})
            self.assertNotEqual(self.client.get(execution_path, execution_payload).status_code, 200)
            self.assertIsNone(self._platform_service_fee_detail(order)['fee_coin_hundredths'])
            self.assertIsNone(self.ok(self.client.get(period_path, month))['net_coin_hundredths'])
            self.assertIn(order.pk, period_revenue(start, end)['invalid_order_ids'])
            with self.assertRaises(ValidationError):
                verify_refund_wallet_event(refund)
            transaction.set_rollback(True)

    @override_settings(ORDER_CONTINUATION_REWARD_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def exercise_vip_continuation_fee(self, *, price, reward_expected):
        from orders.models import OrderContinuation, OrderContinuationReward
        from orders.tasks import award_continuations
        from stores.db import transaction

        self.authorize_platform_service_fee_store()
        order, _, claim_id = self._prepare_verified_continuation(fixture_wallet_conversion=True, vip_price=price)
        original = price * 10
        deal = original * 9 // 10
        provider = original * 8 // 10
        self.assertEqual((order.original_amount, order.amount, order.boss_discount),
                         (price, deal // 10, (original - deal) // 10))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -deal, 100), ('INCOME', provider, 100), ('SHOP_INCOME', deal - provider, 100)])
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.fee_coin_hundredths), (original, original // 100))
        detail = self._platform_service_fee_detail(order)
        self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('ACCRUED', original // 100))
        plan = order.precise_settlement
        with transaction.atomic():
            altered = {**plan.vip_discount_terms, 'boss_type_id': plan.vip_discount_terms['boss_type_id'] + 1}
            type(plan).objects.filter(pk=plan.pk).update(vip_discount_terms=altered)
            self.assertIsNone(self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
                              ['fee_coin_hundredths'])
            month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
            self.assertIsNone(self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month))
                              ['net_coin_hundredths'])
            transaction.set_rollback(True)
        self.assertEqual(award_continuations(), int(reward_expected))
        self.assertEqual(award_continuations(), 0)
        claim = OrderContinuation.objects.get(pk=claim_id)
        if reward_expected:
            reward = OrderContinuationReward.objects.get(continuation=claim)
            self.assertEqual((reward.transaction.amount, reward.transaction.coin_units_per_coin), (5000, 100))
        else:
            self.assertEqual(claim.reward_state, 'INELIGIBLE')
            self.assertFalse(OrderContinuationReward.objects.filter(continuation=claim).exists())

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       ORDER_CONTINUATION_REWARD_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_vip_continuation_full_refund_uses_exact_cash_deposit_tail(self):
        self.exercise_vip_continuation_full_refund(available=20001)

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       ORDER_CONTINUATION_REWARD_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_vip_continuation_full_refund_uses_pending_then_available_balance(self):
        self.exercise_vip_continuation_full_refund(available=21000)

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       ORDER_CONTINUATION_REWARD_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_vip_continuation_full_refund_proves_original_zero_wallet_before_deposit(self):
        self.exercise_vip_continuation_full_refund(available=0)

    def exercise_vip_continuation_full_refund(self, *, available):
        from orders.models import NegotiationProposal, OrderContinuation
        from stores.db import transaction
        from wallet.models import CashDepositTopup, RefundDepositDeficit, get_platform_wallet

        self.authorize_platform_service_fee_store()
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'CASH', 0
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        paid_deposit = profile.effective_deposit_required
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'support:edit', 'escort:deposit_topup', 'wallet:adjust']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
            'amount': paid_deposit, 'reason': '隔离测试现金押金', 'reference': 'VIP-RENEWAL-FULL-DEP',
            'client_request_id': 'vip-full-deposit-receipt',
        }, format='json'))
        order, _, claim_id = self._prepare_verified_continuation(
            fixture_wallet_conversion=True, vip_price=21000, before_start=True)
        claim = OrderContinuation.objects.get(pk=claim_id)
        wallet = Wallet.objects.get(user=self.provider)
        buyer = Wallet.objects.get(user=self.boss)
        store = get_platform_wallet()
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {
            'amount': available - wallet.balance, 'coin_units_per_coin': 100, 'remark': '隔离测试续单退款余额',
            'client_request_id': 'vip-full-provider-wallet',
        }, format='json'))
        self.ok(self.client.post(f'/api/admin/continuations/{claim_id}/', {
            'decision': 'VERIFIED', 'note': '核对原服务与续单', 'client_request_id': 'vip-full-claim-review',
        }, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/',
                                 {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        account_id = self.accounts[self.provider.pk].pk
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [account_id],
            'reason': '双方确认续单全退', 'client_request_id': 'vip-full-case',
        }, format='json'))
        base = f'/api/admin/aftersales/{case["id"]}/'
        query = {'refund_units': 189000, 'coin_units_per_coin': 100}
        preview = self.ok(self.client.get(base + 'negotiation-preview/', query))['provider_terms'][0]
        self.assertEqual((preview['original_income_units'], preview['additional_units'], preview['burden_units']),
                         (168000, 21000, 189000))
        terms = self.ok(self.client.post(base + 'negotiation-proposal/', {
            **query, 'request_id': 'vip-full-proposal', 'expected_version': 0, 'explanation': '双方确认续单全退',
            'provider_terms': [{'account_id': account_id, 'retained_units': 0}],
        }, format='json'))
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/negotiation-proposal/',
                {'proposal_id': terms['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        path = base + 'negotiation-execution/'
        payload = {'proposal_id': terms['id'], 'client_request_id': 'vip-full-refund'}
        signed = NegotiationProposal.objects.get(pk=terms['id'])
        with transaction.atomic():
            signed.decisions.filter(role='BOSS').update(decided_at=signed.created_at - timedelta(seconds=1))
            rejected = self.client.post(path, payload, format='json')
            self.assertIn('百分位退款的参与方确认时点待核对', rejected.data['msg'])
            self.assertFalse(order.refund_records.exists())
            transaction.set_rollback(True)
        funding = self.ok(self.client.get(base + 'negotiation-funding/', query))['providers'][0]
        self.assertEqual((funding['pending_income_units'], funding['wallet_units'], funding['deposit_units'],
                          funding['shortfall_units']), (168000, available, 21000 - available, 0))
        if available < 21000:
            with override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=False):
                refused = self.client.post(path, payload, format='json')
                self.assertNotEqual(refused.data['code'], 0, refused.data)
                self.assertFalse(order.refund_records.exists())
            source = CashDepositTopup.objects.get(profile=profile)
            with transaction.atomic():
                Transaction.objects.filter(pk=source.platform_transaction_id).update(coin_units_per_coin=100)
                rejected = self.client.post(path, payload, format='json')
                self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                self.assertFalse(order.refund_records.exists())
                self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, available)
                self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, buyer.balance)
                self.assertEqual(Wallet.objects.get(pk=store.pk).balance, store.balance)
                self.assertFalse(RefundDepositDeficit.objects.filter(profile=profile).exists())
                transaction.set_rollback(True)
        result = self.ok(self.client.post(path, payload, format='json'))
        self.assert_vip_full_refund_result(order, claim, path, payload, result, wallet, buyer, store,
                                           paid_deposit, available)

    def assert_vip_full_refund_result(self, order, claim, path, payload, result, wallet, buyer, store,
                                      paid_deposit, available):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from orders.models import NegotiationExecution
        from orders.precise_negotiation import VIP_RENEWAL_FULL_WALLET_EVIDENCE
        from orders.services import settle_order
        from orders.tasks import award_continuations
        from rest_framework.exceptions import ValidationError
        from stores.db import transaction

        deposit = 21000 - available
        parent_fee = claim.original_order.platform_service_fees.get()
        execution = NegotiationExecution.objects.get(pk=result['execution_id'])
        share = execution.shares.get()
        self.assertEqual((share.pending_deduction, share.wallet_deduction, share.deposit_deduction, share.retained_income),
                         (168000, available, deposit, 0))
        self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, 0)
        self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, buyer.balance + 189000)
        self.assertEqual(list(order.point_allocations.values_list('amount', 'refunded_amount')), [(189000, 189000)])
        self.assertEqual(verify_refund_wallet_event(execution.refund).amount, 189000)
        if deposit:
            gap = execution.refund.deposit_deficits.get()
            self.assertEqual((gap.amount, gap.remaining, gap.coin_units_per_coin, gap.source_store_transaction.amount),
                             (deposit, deposit, 100, -deposit))
            self.assertEqual(gap.profile.deposit_paid_hundredths, paid_deposit * 10 - deposit)
        self.login(self.provider)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'COMPLETION', 'image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        if available == 21000:
            with transaction.atomic():
                settle_order(Order.objects.select_for_update().get(pk=order.pk))
            order.refresh_from_db()
            self.assertIsNotNone(order.settled_at)
            self.assertIsNone(order.funding_benefits_resolved_at)
            refund = execution.refund
            evidence = refund.benefit_effects[VIP_RENEWAL_FULL_WALLET_EVIDENCE]
            changed = {**refund.benefit_effects, VIP_RENEWAL_FULL_WALLET_EVIDENCE: {**evidence, 'available_before': 0}}
            with transaction.atomic():
                type(refund).objects.filter(pk=refund.pk).update(benefit_effects=changed)
                transaction_count = order.transactions.count()
                with self.assertLogs('engagement.tasks', level='ERROR'):
                    confirm_due_consumption()
                order.refresh_from_db()
                self.assertIsNone(order.funding_benefits_resolved_at)
                self.assertEqual(order.transactions.count(), transaction_count)
                transaction.set_rollback(True)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.funding_benefits_resolved_at)
        expected = [('PAY', -189000, 100), ('REFUND', 189000, 100)]
        if available:
            expected.append(('REFUND', -available, 100))
        if deposit:
            expected.append(('DEPOSIT_INCOME', -deposit, 100))
        expected.append(('SHOP_INCOME', 21000, 100))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         expected)
        self.assertEqual(Wallet.objects.get(pk=store.pk).balance, store.balance + 21000 - deposit)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths), ('NOT_DUE', 210000, 0, 0))
        self.assertEqual(claim.original_order.platform_service_fees.get().pk, parent_fee.pk)
        self.assertEqual(award_continuations(), 0)
        claim.refresh_from_db()
        self.assertEqual(claim.reward_state, 'INELIGIBLE')
        self.login(self.admin)
        with override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=False, WALLET_BOOK_WRITE_GATE_ENABLED=True), patch(
                'orders.referral_refund_lifecycle.admit_wallet_write') as admit:
            self.assertEqual(self.ok(self.client.post(path, payload, format='json')), result)
            admit.assert_not_called()
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], 0)
        month = {'month': timezone.localtime(order.settled_at).strftime('%Y-%m')}
        period = '/api/admin/orders/platform-service-fees/'
        self.assertEqual(self.ok(self.client.get(period, month))['net_coin_hundredths'], parent_fee.fee_coin_hundredths)
        refund = execution.refund
        evidence = refund.benefit_effects[VIP_RENEWAL_FULL_WALLET_EVIDENCE]
        self.assertEqual((evidence['wallet_id'], evidence['available_before']), (wallet.pk, available))
        with transaction.atomic():
            changed = {**refund.benefit_effects, VIP_RENEWAL_FULL_WALLET_EVIDENCE: {**evidence, 'available_before': available + 1}}
            type(refund).objects.filter(pk=refund.pk).update(benefit_effects=changed)
            self.assertNotEqual(self.client.get(path, payload).status_code, 200)
            self.assertIsNone(self.ok(self.client.get(period, month))['net_coin_hundredths'])
            with self.assertRaises(ValidationError):
                verify_refund_wallet_event(refund)
            transaction.set_rollback(True)
        if deposit:
            for invalid in ({'coin_units_per_coin': 10}, {'balance_before': deposit - 1, 'balance_after': -1}):
                with transaction.atomic():
                    Transaction.objects.filter(pk=gap.source_store_transaction_id).update(**invalid)
                    self.assertNotEqual(self.client.get(path, payload).status_code, 200)
                    self.assertIsNone(self.ok(self.client.get(period, month))['net_coin_hundredths'])
                    transaction.set_rollback(True)
        with transaction.atomic():
            Transaction.objects.create(wallet=wallet, order=order, tx_type='EARNINGS_FREEZE', amount=-1,
                                       coin_units_per_coin=100, balance_before=1, balance_after=0)
            self.assertNotEqual(self.client.get(path, payload).status_code, 200)
            self.assertIsNone(self.ok(self.client.get(period, month))['net_coin_hundredths'])
            transaction.set_rollback(True)

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_vip_wallet_checkout_rolls_back_insufficient_principal_and_refunds_prestart(self):
        from engagement.models import DefaultPaymentSource
        from wallet.models import get_platform_wallet
        from wallet.services import get_wallet

        self.authorize_platform_service_fee_store()
        self.ok(self.recharge())
        buyer = get_wallet(account=self.accounts[self.boss.pk], user=self.boss)
        recipient = get_wallet(account=self.accounts[self.provider.pk], user=self.provider)
        shop = get_platform_wallet()
        for wallet in (buyer, recipient, shop):
            funds = ('balance', 'frozen_amount', 'total_recharge', 'total_gift')
            for field in funds:
                setattr(wallet, field, getattr(wallet, field) * 10)
            wallet.coin_units_per_coin = 100
            wallet.save(update_fields=['coin_units_per_coin', *funds])
        self._set_vip_price(20000, commission_rate=7)
        initial = buyer.balance
        self.login(self.boss)
        payload = {'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
                   'support_contact_id': self.card.pk, 'client_request_id': 'vip-precise-cancelled',
                   'expected_amount': 180000, 'coin_units_per_coin': 100}
        self.assertNotEqual(self.client.post('/api/orders/create/', payload, format='json').data['code'], 0)
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, initial)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Transaction.objects.filter(tx_type='PAY').exists())

        self.service.commission_rate = 20
        self.service.save(update_fields=['commission_rate'])
        Wallet.objects.filter(pk=recipient.pk).update(coin_units_per_coin=10)
        self.assertNotEqual(self.client.post('/api/orders/create/', payload, format='json').data['code'], 0)
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, initial)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Transaction.objects.filter(tx_type='PAY').exists())
        Wallet.objects.filter(pk=recipient.pk).update(coin_units_per_coin=100)
        created = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
        order = Order.objects.get(pk=created['id'])
        self.assertEqual(order.precise_settlement.paid_amount, 180000)
        self.login(self.admin)
        path = f'/api/admin/orders/{order.pk}'
        quote = self.ok(self.client.get(f'{path}/refund-preview/'))
        payload = {'reason': '折扣订单未开工全退', 'plan_token': quote['plan_token'],
                   'client_request_id': 'vip-precise-prestart-refund'}
        actual = self.ok(self.client.post(f'{path}/refund/', payload, format='json'))
        replay = self.ok(self.client.post(f'{path}/refund/', payload, format='json'))
        self.assertEqual(actual['refund_summary']['records'], replay['refund_summary']['records'])
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -180000, 100), ('REFUND', 180000, 100)])
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual((source.amount, source.refunded_amount), (180000, 180000))
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, initial)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.payment_id, fee.cancellation_refund_id, fee.original_coin_hundredths,
                          fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                         ('NOT_DUE', order.precise_settlement.payment_id, order.refund_records.get().pk, 200000, 0, 0))

    @override_settings(ORDER_CONTINUATION_REWARD_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
                       ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_prestart_continuation_full_refund_records_zero_without_changing_the_parent_fee(self):
        from orders.models import OrderContinuation
        from orders.tasks import award_continuations

        self.authorize_platform_service_fee_store()
        order, _, claim_id = self._prepare_verified_continuation(fixture_wallet_conversion=True, before_start=True)
        claim = OrderContinuation.objects.get(pk=claim_id)
        parent_fee = claim.original_order.platform_service_fees.get()
        self.login(self.admin)
        path = f'/api/admin/orders/{order.pk}/refund/'
        token = self.ok(self.client.get(path.replace('/refund/', '/refund-preview/')))['plan_token']
        payload = {'reason': '续单开工前全退', 'plan_token': token, 'client_request_id': 'cancel-unstarted-renewal'}
        first = self.ok(self.client.post(path, payload, format='json'))
        second = self.ok(self.client.post(path, payload, format='json'))
        self.assertEqual(first['refund_summary']['records'], second['refund_summary']['records'])
        fee = order.platform_service_fees.get()
        refund = order.refund_records.get()
        self.assertEqual((fee.status, fee.payment_id, fee.cancellation_refund_id, fee.fee_coin_hundredths),
                         ('NOT_DUE', order.transactions.get(tx_type='PAY').pk, refund.pk, 0))
        self.assertEqual(refund.customer_transaction.amount, 189000)
        parent_fee.refresh_from_db()
        self.assertEqual((parent_fee.status, parent_fee.fee_coin_hundredths), ('ACCRUED', 100))
        self.assertEqual(self._platform_service_fee_detail(order)['fee_coin_hundredths'], 0)
        self.assertEqual(award_continuations(), 0)

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_single_addon_settles_actual_principal_and_original_commission(self):
        from console.deposit_addon_clearance import addon_clearance
        from console.roi_period import period_revenue
        from console.payroll_refund_performance import monthly_payment_refund_events

        order, payment, _, recipient, shop, payment_path, result = self._buy_precise_addon()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.consumption_confirmed_at)
        self.assertEqual(confirm_due_consumption(), 0)
        recipient.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((recipient.balance, shop.balance), (2325, 175))
        self.assertEqual(payment.settlements.get().income_transaction.amount, 930)
        revenue = period_revenue(order.precise_settlement.payment.created_at, timezone.now() + timedelta(seconds=1))
        self.assertEqual((revenue['paid_units'], revenue['refunded_units']), (250, 0))
        events = monthly_payment_refund_events(timezone.localdate().replace(day=1))
        self.assertEqual(sorted(row['amount_fen'] for row in events if row['order_id'] == order.pk), [100, 150])
        self.login(self.boss)
        self.assertEqual(self.ok(self.client.post(payment_path, {}, format='json')), result)
        self.assertEqual(self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['settlement_status'], 'SETTLED')
        self.login(self.admin)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual(detail['precise_income'], {'coin_units_per_coin': 100, 'provider_income': 2325, 'shop_income': 175})
        day = timezone.localdate().isoformat()
        roi = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))['operating']
        self.assertEqual((roi['provider_cost_fen'], roi['realized_shop_income_fen'], roi['unknown_cost_order_ids']),
                         (232, 17, []))
        self.login(self.provider)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual(detail['precise_income']['posted_income'], 2325)
        breakdown = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual((breakdown['status'], breakdown['coin_units_per_coin'],
                          breakdown['totals']['posted_income_raw']), ('POSTED', 100, 2325))
        self.assertEqual([breakdown['main_segments'][0]['posted_income_raw'],
                          breakdown['addon_earnings'][0]['posted_income_raw']], [1395, 930])
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=True):
            SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
            report = ProviderReport.objects.get(order=order, provider=self.provider)
            submitted = next(row for row in self.ok(self.client.get('/api/wallet/reports/')) if row['id'] == report.pk)
            self.login(self.admin)
            reviewed = self.ok(self.client.get(f'/api/admin/reports/{report.pk}/'))
            for row in (submitted, reviewed):
                self.assertEqual((row['amount'], row['expected_income'], row['payout_amount'],
                                  row['precise_income']['posted_income']), (1500, 1395, 1395, 2325))
            self.login(self.provider)
        addon_evidence = addon_clearance(self.provider.escort_profile, recipient)
        self.assertEqual((addon_evidence['pending'], addon_evidence['needs_review'],
                          addon_evidence['income_transaction_ids']), (0, False, [payment.settlements.get().income_transaction_id]))
        Transaction.objects.filter(pk=payment.settlements.get().income_transaction_id).update(coin_units_per_coin=10)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertIsNone(detail['precise_income']['posted_income'])

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_single_addon_returns_exact_principal_and_settles_net_main_share(self):
        self._exercise_precise_addon_refund(1000)

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_single_addon_partial_refund_preserves_main_and_shop_earnings(self):
        self._exercise_precise_addon_refund(500)

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_addon_partial_refund_charges_original_main_pending_for_remainder(self):
        self._exercise_precise_addon_refund(900, commission_rate=20)

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_addon_refund_keeps_fractional_original_commission(self):
        self._exercise_precise_addon_refund(1400, addon_price=150)

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_addon_full_refund_preserves_original_fractional_commission(self):
        self._exercise_precise_addon_refund(1500, addon_price=150)

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_addon_posts_fractional_original_commission_after_catalog_change(self):
        from console.deposit_addon_clearance import addon_clearance
        from console.roi_period import service_payment_cost
        from orders.precise_addon import PRECISE_PRINCIPAL_SPLIT

        order, payment, _, recipient, shop, payment_path, original = self._buy_precise_addon(addon_price=150)
        self.service.commission_rate = 25
        self.service.save(update_fields=['commission_rate'])
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        recipient.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((recipient.balance, shop.balance), (2790, 210))
        posted = payment.settlements.get()
        self.assertEqual((posted.income_transaction.amount, posted.shop_income_transaction.amount), (1395, 105))
        clearance = addon_clearance(self.provider.escort_profile, recipient)
        self.assertEqual((clearance['pending'], clearance['needs_review'], clearance['income_transaction_ids']),
                         (0, False, [posted.income_transaction_id]))
        self.assertEqual(service_payment_cost(order, order.precise_settlement.payment.created_at,
                                              timezone.now() + timedelta(seconds=1))['provider'], 2790)
        self.login(self.provider)
        breakdown = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual(breakdown['addon_earnings'][0]['posted_income_raw'], 1395)
        self.login(self.boss)
        self.assertEqual(self.ok(self.client.post(payment_path, {}, format='json')), original)
        self.login(self.admin)
        detail_url = f'/api/admin/orders/{order.pk}/'
        self.assertEqual(self.ok(self.client.get(detail_url))['precise_income']['shop_income'], 210)
        terms = dict(payment.benefit_terms)
        terms.pop(PRECISE_PRINCIPAL_SPLIT)
        type(payment).objects.filter(pk=payment.pk).update(benefit_terms=terms)
        self.assertEqual(self.ok(self.client.get(detail_url))['settlement_status'], 'REVIEW')

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_addon_two_separate_refunds_replay_and_settle_one_payment(self):
        self._exercise_addon_refund_rounds(addon_price=100, refund_amounts=(400, 600))

    @override_settings(**SERVICE_FUNDING_SETTINGS)
    def test_precise_addon_two_refunds_keep_fractional_pending_between_rounds(self):
        self._exercise_addon_refund_rounds(addon_price=150, refund_amounts=(1300, 100))

    def _exercise_addon_refund_rounds(self, *, addon_price, refund_amounts):
        from console.roi_period import _verified_addon_costs
        from orders.models import AfterSale
        from stores.db import transaction

        order, payment, buyer, recipient, shop, _, _ = self._buy_precise_addon(addon_price=addon_price)
        addon_input, addon_shop = addon_price * 10, addon_price * 7 // 10
        addon_income = addon_input - addon_shop
        total_returned = sum(refund_amounts)
        path = f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
        case_body = {'order_id': order.pk, 'reason': '逐笔确认实际未提供的加购',
                     'affected_provider_account_ids': [self.accounts[self.provider.pk].pk],
                     'affected_segment_ids': [payment.intent.segment_id], 'addon_payment_id': payment.pk}
        saved_receipts = []
        cases = []
        available = addon_income
        for index, amount in enumerate(refund_amounts, 1):
            lots = [1, amount - 1] if index == 1 else [amount]
            addon_deduction = min(available, amount)
            available -= addon_deduction
            self.login(self.admin)
            case_request = f'precise-addon-refund-round-{index}'
            case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
                **case_body, 'client_request_id': case_request,
            }, format='json'))
            cases.append(case)
            payload = {'case_id': case['id'], 'request_id': f'precise-addon-plan-{index}', 'create_only': True,
                       'case_request_id': case_request, 'amount_raw': amount, 'coin_units_per_coin': 100,
                       'explanation': '原履约人和客户确认本次退还金额'}
            proposal = self.ok(self.client.post(path, payload, format='json'))
            self.assertEqual([part['amount_raw'] for part in proposal['refund_sources']], lots)
            decide = f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
            for user in (self.boss, self.provider):
                self.login(user)
                self.ok(self.client.post(decide, {'accepted': True}, format='json'))
            self.login(self.admin)
            if index == 1:
                extra = {key: value for key, value in payload.items() if key not in ('create_only', 'case_request_id')}
                repeated = self.client.post(path, {**extra, 'amount_raw': 100, 'request_id': 'same-episode-extra'}, format='json')
                self.assertNotEqual(repeated.data['code'], 0, repeated.data)
            execute = f'{path}{proposal["id"]}/execute/'
            result = self.ok(self.client.post(execute, {}, format='json'))
            receipt = result['execution_receipt']
            self.assertEqual((receipt['amount_raw'], receipt['wallet_amount'], receipt['coin_units_per_coin']),
                             (amount, amount, 100))
            self.assertEqual(result['provider_income_retained_raw'], available)
            saved_receipts.append((execute, receipt, available))
            participant = result['participants'][0]
            self.assertEqual((participant['addon_pending_deduction_raw'], participant['main_pending_deduction_raw']),
                             (addon_deduction, amount - addon_deduction))
            if index == 1:
                repeated = self.client.post(path, {**extra, 'amount_raw': 100, 'request_id': 'same-episode-extra'}, format='json')
                self.assertNotEqual(repeated.data['code'], 0, repeated.data)
            self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '本次协商退款结案'}, format='json'))
            for original_path, original_receipt, retained in saved_receipts:
                replay = self.ok(self.client.post(original_path, {}, format='json'))
                self.assertEqual((replay['execution_receipt'], replay['provider_income_retained_raw']), (original_receipt, retained))
            if index == 1:
                with transaction.atomic():
                    first_case = AfterSale.objects.get(pk=case['id'])
                    AfterSale.objects.filter(pk=first_case.pk).update(history=first_case.history[:-1])
                    reopened = self.client.post('/api/admin/aftersales/open-negotiation/', {
                        **case_body, 'client_request_id': 'precise-addon-refund-round-2',
                    }, format='json')
                    self.assertNotEqual(reopened.data['code'], 0, reopened.data)
                    first_case.refresh_from_db()
                    self.assertEqual(first_case.status, 'RESOLVED')
                    transaction.set_rollback(True)
        self.assertEqual(cases[0]['id'], cases[1]['id'])
        self.assertNotEqual(cases[0]['created_at'], cases[1]['created_at'])
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, total_returned)
        self.assertEqual(list(payment.allocations.order_by('pk').values_list('refunded_amount', 'lot__remaining')),
                         [(1, 1), (total_returned - 1, total_returned - 1)])
        self.assertEqual(payment.refund_records.count(), 2)
        with transaction.atomic():
            current = AfterSale.objects.get(pk=cases[0]['id'])
            history = [entry for entry in current.history if not (
                entry['status'] == 'RESOLVED' and entry['client_request_id'] == 'precise-addon-refund-round-1')]
            AfterSale.objects.filter(pk=current.pk).update(history=history)
            for original_path, _, _ in saved_receipts:
                view = original_path.removesuffix('execute/') + 'execution-receipt/'
                self.assertIsNone(self.ok(self.client.get(view))['execution_receipt'])
            transaction.set_rollback(True)

        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {'completion_image': flow.screenshot()}, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.consumption_confirmed_at)
        self.assertEqual(confirm_due_consumption(), 0)
        recipient.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((recipient.balance, shop.balance, payment.settlements.get().amount),
                         (1395 + addon_income - total_returned, 105 + addon_shop, available))
        self.assertEqual((payment.consumption.refunded_units, payment.consumption.refunded_principal_units),
                         (total_returned // 10, total_returned // 10))
        self.assertEqual(_verified_addon_costs([payment], payment.paid_at, timezone.now() + timedelta(seconds=1)),
                         {'provider': (addon_income - total_returned) // 10, 'gift_compensation': 0})
        for original_path, original_receipt, retained in saved_receipts:
            replay = self.ok(self.client.post(original_path, {}, format='json'))
            self.assertEqual((replay['execution_receipt'], replay['provider_income_retained_raw']), (original_receipt, retained))
        buyer.refresh_from_db()
        self.assertEqual((buyer.balance, payment.refund_records.count()), (total_returned, 2))

    def _exercise_precise_addon_refund(self, amount, *, commission_rate=7, addon_price=100, selected_main=False):
        from console.deposit_addon_clearance import addon_clearance
        from console.roi_period import _verified_addon_costs
        from engagement.license_addon_review import _denial_baseline, _verify_payment_and_refund_history
        from orders.models import OrderAddonRefundProposal, OrderParticipationSegment
        from stores.db import transaction

        order, payment, buyer, recipient, shop, _, _ = self._buy_precise_addon(commission_rate, addon_price=addon_price,
                                                                             selected_main=selected_main)
        if selected_main:
            from orders.precise_settlement import verify_plan
            verify_plan(order, order.precise_settlement, list(order.providers.order_by('pk')))
        addon_amount = addon_price * 10
        main_shop, addon_shop = 1500 * commission_rate // 100, addon_amount * commission_rate // 100
        main_income, addon_income = 1500 - main_shop, addon_amount - addon_shop
        addon_recovery = min(addon_income, amount)
        main_recovery = amount - addon_recovery
        self.login(self.admin)
        case_body = {
            'order_id': order.pk, 'reason': '隔离加购未交付',
            'affected_provider_account_ids': [self.accounts[self.provider.pk].pk],
            'affected_segment_ids': [payment.intent.segment_id], 'addon_payment_id': payment.pk,
            'client_request_id': 'precise-addon-refund-case',
        }
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', case_body, format='json'))
        self.assertEqual(case['addon_payment_coin_units_per_coin'], 100)
        self.assertEqual(self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', case_body, format='json')), case)
        path = f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
        payload = {'case_id': case['id'], 'request_id': 'precise-addon-refund', 'create_only': True,
                   'case_request_id': case_body['client_request_id'],
                   'amount_raw': amount, 'explanation': '双方确认退回加购未交付部分', 'coin_units_per_coin': 100}
        self.assertEqual(self.client.post(path, {key: value for key, value in payload.items() if key != 'coin_units_per_coin'},
                                          format='json').status_code, 409)
        proposal = self.ok(self.client.post(path, payload, format='json'))
        self.assertEqual((proposal['amount_raw'], proposal['coin_units_per_coin']), (amount, 100))
        if addon_shop % 10:
            person = proposal['participants'][0]
            self.assertEqual((person['share_plan'][0]['income'], person['addon_pending_deduction_raw'],
                              person['main_pending_deduction_raw']), (addon_income, addon_recovery, main_recovery))
        self.assertEqual([(row['amount_raw'], row['coin_units_per_coin']) for row in proposal['refund_sources']],
                         [(1, 100), (amount - 1, 100)])
        decide = f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
        if addon_shop % 10:
            with transaction.atomic():
                self.login(self.boss)
                last_source = payment.allocations.order_by('pk').last()
                type(last_source.lot).objects.filter(pk=last_source.lot_id).update(coin_units_per_coin=10)
                invalid_decision = self.client.post(decide, {'accepted': True}, format='json')
                self.assertNotEqual(invalid_decision.status_code, 200)
                self.assertIsNone(OrderAddonRefundProposal.objects.get(pk=proposal['id']).decisions.get(role='BOSS').accepted)
                transaction.set_rollback(True)
        for user in (self.boss, self.provider):
            self.login(user)
            signed = self.ok(self.client.post(decide, {'accepted': True}, format='json'))
            self.assertEqual((signed['amount_raw'], signed['coin_units_per_coin']), (amount, 100))
        self.login(self.admin)
        ready = self.ok(self.client.get(path))[0]
        self.assertTrue(ready['execution_available'])
        self.assertEqual(ready['provider_income_retained_raw'], addon_income - addon_recovery)
        execute = f'{path}{proposal["id"]}/execute/'
        result = self.ok(self.client.post(execute, {}, format='json'))
        receipt = result['execution_receipt']
        self.assertEqual((receipt['amount_raw'], receipt['wallet_amount'], receipt['coin_units_per_coin']), (amount, amount, 100))
        refund = payment.refund_records.get()
        self.assertEqual((refund.wallet_deduction, refund.deposit_deduction), (0, 0))
        if addon_shop % 10:
            pending = refund.proposal.precise_pending_plan
            self.assertEqual((pending['addon_pending_deduction'], pending['main_pending_deduction']),
                             (addon_recovery, main_recovery))
            person = result['participants'][0]
            self.assertEqual((person['addon_pending_deduction_raw'], person['main_pending_deduction_raw']),
                             (addon_recovery, main_recovery))
            with transaction.atomic():
                OrderAddonRefundProposal.objects.filter(pk=refund.proposal_id).update(
                    precise_pending_plan={**pending, 'main_pending_deduction': main_recovery + 1})
                self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))['execution_receipt'])
                transaction.set_rollback(True)
            with transaction.atomic():
                refund.proposal.decisions.filter(role='PROVIDER').update(decided_at=None)
                self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))['execution_receipt'])
                self.login(self.provider)
                self.assertEqual(self.client.get(decide).status_code, 409)
                transaction.set_rollback(True)
            with transaction.atomic():
                type(payment.intent).objects.filter(pk=payment.intent_id).update(confirmation_coin_units_per_coin=10)
                self.login(self.boss)
                self.assertEqual(self.client.get(decide).status_code, 409)
                transaction.set_rollback(True)
            self.login(self.admin)
        else:
            self.assertEqual((refund.addon_pending_deduction, refund.main_pending_deduction),
                             (addon_recovery // 10, main_recovery // 10))
        self.assertEqual(list(payment.allocations.order_by('pk').values_list('refunded_amount', 'lot__remaining')),
                         [(1, 1), (amount - 1, amount - 1)])
        buyer.refresh_from_db()
        self.assertEqual(buyer.balance, amount)
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '加购原路退款'}, format='json'))
        self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        stored_sources = refund.proposal.source_plan
        wrong_sources = [{**part, 'amount_raw': part['amount_raw'] + delta} for part, delta in zip(stored_sources, (1, -1))]
        OrderAddonRefundProposal.objects.filter(pk=refund.proposal_id).update(source_plan=wrong_sources)
        self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))['execution_receipt'])
        self.assertNotEqual(self.client.post(execute, {}, format='json').status_code, 200)
        OrderAddonRefundProposal.objects.filter(pk=refund.proposal_id).update(source_plan=stored_sources)
        if amount == 500:
            with transaction.atomic():
                first, second = payment.allocations.order_by('pk')
                payment.allocations.filter(pk=first.pk).update(refunded_amount=0)
                payment.allocations.filter(pk=second.pk).update(refunded_amount=amount)
                self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))['execution_receipt'])
                transaction.set_rollback(True)
            with self.subTest(evidence='another order segment'), transaction.atomic():
                self.service.price = 40
                self.service.save(update_fields=['price'])
                self.login(self.boss)
                another = self.ok(self.client.post('/api/orders/create/', {
                    'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
                    'support_contact_id': self.card.pk, 'client_request_id': 'precise-addon-other-segment',
                }, format='json'))['id']
                other_segment = OrderParticipationSegment.objects.get(attribution__order_id=another)
                refund.earning_deductions.update(segment=other_segment)
                self.login(self.admin)
                self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))['execution_receipt'])
                transaction.set_rollback(True)
            with self.subTest(evidence='refund and credit unit'), transaction.atomic():
                credit = refund.buyer_transaction
                type(refund).objects.filter(pk=refund.pk).update(buyer_coin_units_per_coin=10)
                Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10,
                    amount=amount // 10, balance_after=credit.balance_before + amount // 10)
                self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))['execution_receipt'])
                transaction.set_rollback(True)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
            'completion_image': flow.screenshot(),
        }, format='multipart'))
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.consumption_confirmed_at)
        self.assertEqual(confirm_due_consumption(), 0)
        recipient.refresh_from_db()
        shop.refresh_from_db()
        net_provider = main_income + addon_income - amount
        self.assertEqual((recipient.balance, shop.balance), (net_provider, main_shop + addon_shop))
        addon_settlement = payment.settlements.get()
        self.assertEqual(addon_settlement.amount, addon_income - addon_recovery)
        self.assertEqual(getattr(addon_settlement.income_transaction, 'amount', 0), addon_income - addon_recovery)
        self.assertEqual(getattr(addon_settlement.shop_income_transaction, 'amount', 0), addon_shop - main_recovery)
        main_plan = order.precise_settlement
        self.assertEqual(main_plan.shares.get().income_transaction.amount, main_income - main_recovery)
        self.assertEqual(main_plan.shop_transaction.amount, main_shop + main_recovery)
        self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'player_dashboard:view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        board = self.ok(self.client.get('/api/admin/dashboard/player'))
        self.assertEqual([row['value'] for row in board['rank']['income']], [main_income - main_recovery])
        if main_recovery and amount < addon_amount:
            with transaction.atomic():
                type(refund).objects.filter(pk=refund.pk).update(created_at=main_plan.finalized_at + timedelta(seconds=1))
                self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))['execution_receipt'])
                transaction.set_rollback(True)
        refund_at = refund.buyer_transaction.created_at
        end = timezone.now() + timedelta(seconds=1)
        self.assertEqual(_verified_addon_costs([payment], payment.paid_at, end),
                         {'provider': (addon_income - amount) // 10, 'gift_compensation': 0})
        self.assertEqual(_verified_addon_costs([payment], payment.paid_at, refund_at),
                         {'provider': addon_income // 10, 'gift_compensation': 0})
        self.assertEqual(_verified_addon_costs([payment], refund_at, end),
                         {'provider': -(amount // 10), 'gift_compensation': 0})
        consumption = payment.consumption
        _verify_payment_and_refund_history(consumption)
        self.assertEqual((consumption.paid_units, consumption.refunded_units, consumption.refunded_principal_units),
                         (addon_price, amount // 10, amount // 10))
        if amount == addon_amount:
            self.assertEqual(_denial_baseline(consumption)[2], addon_price)
        else:
            points = consumption.license_decisions['points']
            self.assertEqual(points['refunded_principal_at_decision'], amount // 10)
            self.assertGreater(consumption.awarded_points, 0)
            self.assertEqual(consumption.awarded_points, points['points_at_decision_hundredths'])
        day = timezone.localdate().isoformat()
        roi = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))['operating']
        self.assertEqual((roi['paid_consumption_fen'], roi['refunded_consumption_fen'], roi['net_consumption_fen']),
                         (150 + addon_price, amount // 10, (1500 + addon_amount - amount) // 10))
        self.assertEqual((roi['provider_cost_fen'], roi['realized_shop_income_fen'], roi['unknown_cost_order_ids']),
                         (net_provider // 10, (main_shop + addon_shop) // 10, []))
        self.login(self.provider)
        breakdown = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual((breakdown['status'], breakdown['totals']['posted_income_raw']), ('POSTED', net_provider))
        self.assertEqual(breakdown['addon_earnings'][0]['posted_income_raw'], addon_income - addon_recovery)
        self.assertFalse(addon_clearance(self.provider.escort_profile, recipient)['needs_review'])
        return order, payment

    def _prepare_verified_continuation(self, *, fixture_wallet_conversion=False, vip_price=None, before_start=False,
                                       selected_principal=False):
        from wallet.models import get_platform_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        self.service.price = 1000
        self.service.save(update_fields=['price'])
        original = self.new_order()
        self.finish(original)
        self._approve_precise_report(original, self.provider)
        confirm_due_consumption()

        if fixture_wallet_conversion:
            shop = get_platform_wallet()
            wallets = [*Wallet.objects.filter(account__in=[self.accounts[self.boss.pk], self.accounts[self.provider.pk]]), shop]
            for wallet in wallets:
                wallet.coin_units_per_coin = 100
                fields = ('balance', 'frozen_amount', 'total_recharge', 'total_gift')
                for field in fields:
                    setattr(wallet, field, getattr(wallet, field) * 10)
                wallet.save(update_fields=['coin_units_per_coin', *fields])
        if vip_price is not None:
            tier = self._set_vip_price(vip_price, commission_rate=20)
        else:
            self.service.price = 18900
            self.service.save(update_fields=['price'])
        self.login(self.boss)
        payload = {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'precise-continuation-order',
        }
        if selected_principal:
            self.enterContext(override_settings(BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True))
            payload.update(coin_units_per_coin=100, expected_amount=self.service.price * 10,
                           gift_balance_amount=0, compensation_balance_amount=0)
        data = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
        order = Order.objects.get(pk=data['id'])
        if vip_price is not None:
            type(tier).objects.filter(pk=tier.pk).update(discount_rate=100)
            type(self.service).objects.filter(pk=self.service.pk).update(commission_rate=40)
        path = f'/api/orders/orders/{order.pk}/continuation/'
        claim = self.ok(self.client.post(path, {'original_order_id': original.pk,
            'client_request_id': 'precise-continuation-submit'}, format='json'))
        if before_start:
            return order, path, claim['id']
        self.finish(order)
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)

        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'support:edit']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        self.ok(self.client.post(f"/api/admin/continuations/{claim['id']}/", {
            'decision': 'VERIFIED', 'note': '核对已完成的原服务与续单', 'client_request_id': 'precise-continue-review',
        }, format='json'))
        return order, path, claim['id']

    def _set_vip_price(self, price, *, commission_rate):
        from engagement.services import config
        from orders.tests.factories import make_boss_type

        operation = config()
        operation.vip_enabled = True
        operation.save(update_fields=['vip_enabled'])
        tier = make_boss_type(name='隔离会员九折', discount_rate=90)
        buyer = self.accounts[self.boss.pk]
        buyer.boss_type = tier
        buyer.save(update_fields=['boss_type'])
        self.service.price, self.service.commission_rate = price, commission_rate
        self.service.save(update_fields=['price', 'commission_rate'])
        return tier

    @override_settings(ORDER_CONTINUATION_REWARD_ENABLED=True)
    def test_precise_default_principal_continuation_pays_one_exact_reward(self):
        from orders.models import OrderContinuation, OrderContinuationReward
        from orders.tasks import award_continuations
        from stores.db import transaction

        order, path, claim_id = self._prepare_verified_continuation(fixture_wallet_conversion=True)
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((payment.amount, payment.coin_units_per_coin), (-189000, 100))
        income = order.transactions.get(tx_type='INCOME')
        Transaction.objects.filter(pk=income.pk).update(balance_after=income.balance_after + 1)
        self.assertEqual(award_continuations(), 0)
        self.assertFalse(OrderContinuationReward.objects.filter(continuation_id=claim_id).exists())
        Transaction.objects.filter(pk=income.pk).update(balance_after=income.balance_after)
        self.assertEqual(award_continuations(), 1)
        self.assertEqual(award_continuations(), 0)
        reward = OrderContinuationReward.objects.get(continuation_id=claim_id)
        self.assertEqual((reward.amount, reward.transaction.amount, reward.transaction.coin_units_per_coin),
                         (500, 5000, 100))
        self.assertTrue(reward.has_verified_payment())
        notice = reward.notice_message
        self.assertIsNotNone(notice)
        self.assertEqual((notice.recipient_account_id, notice.related_order_id), (self.accounts[self.provider.pk].pk, order.pk))
        self.assertIn('50 ', notice.preview)
        self.assertEqual(type(notice).objects.filter(related_order_id=order.pk, title='续单奖励已到账').count(), 1)
        self.login(self.provider)
        receipt = self.ok(self.client.get(path))['rewards'][0]
        self.assertEqual((receipt['amount'], receipt['coin_units_per_coin'], receipt['transaction_id']),
                         (5000, 100, reward.transaction_id))
        with transaction.atomic():
            reward.delete()
            self.assertEqual(award_continuations(), 0)
            OrderContinuation.objects.filter(pk=claim_id).update(reward_state='PENDING')
            order.transactions.filter(tx_type='REWARD').update(remark='')
            self.assertEqual(award_continuations(), 0)
            self.assertEqual(OrderContinuation.objects.get(pk=claim_id).reward_state, 'REVIEW')
            self.assertEqual(order.transactions.filter(tx_type='REWARD').count(), 1)
            transaction.set_rollback(True)

    def test_precise_earnings_deposit_posts_original_ratio_and_stops_at_the_exact_target(self):
        from django.db import connection
        from common.mysql_test_support import mysql_settlement_time
        from wallet.club_rules import DEPOSIT_PERCENT_KEY, DEPOSIT_TARGET_KEY
        from wallet.deposit_amounts import deposit_pool_balance
        from wallet.models import PreciseEarningsDeposit
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY
        from wallet.test_deposit_refund import fund_platform_deposit_pool

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        SystemConfig.objects.update_or_create(key=DEPOSIT_TARGET_KEY, defaults={
            'value': '{"cash_target": 40000, "earnings_target": 84, "version": 1}',
        })
        SystemConfig.objects.update_or_create(key=DEPOSIT_PERCENT_KEY, defaults={'value': '60'})
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'EARNINGS', 0
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        seller = get_wallet(account=profile.account, user=self.provider)
        shop = fund_platform_deposit_pool(100)
        Wallet.objects.filter(pk=seller.pk).update(coin_units_per_coin=100)
        Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=100, balance=1000)
        self.service.price, self.service.commission_rate = 150, 7
        self.service.save(update_fields=['price', 'commission_rate'])
        self.ok(self.recharge())
        Wallet.objects.filter(account=self.accounts[self.boss.pk]).update(
            coin_units_per_coin=100, balance=210000, total_recharge=200000, total_gift=10000,
        )

        for index, held in enumerate((837, 3), start=1):
            SystemConfig.objects.filter(key=DEPOSIT_PERCENT_KEY).update(value='60')
            self.login(self.boss)
            result = self.ok(self.client.post('/api/orders/create/', {
                'service_id': self.service.pk, 'provider_id': profile.account_id, 'support_contact_id': self.card.pk,
                'client_request_id': f'precise-earnings-deposit-{index}',
            }, format='json'))
            order = Order.objects.get(pk=result['id'])
            self.assertEqual(order.service_deposit_percent, 60)
            SystemConfig.objects.filter(key=DEPOSIT_PERCENT_KEY).update(value='10')
            self.finish(order)
            self._approve_precise_report(order, self.provider)
            confirm_due_consumption()
            self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                [('PAY', -1500, 100), ('INCOME', 1395, 100), ('DEPOSIT', -held, 100),
                 ('DEPOSIT_INCOME', held, 100), ('SHOP_INCOME', 105, 100)])
            deposit = order.transactions.get(tx_type='DEPOSIT')
            receipt = order.transactions.get(tx_type='DEPOSIT_INCOME')
            self.assertEqual((receipt.deposit_pair_id, receipt.deposit_owner_id),
                             (deposit.pk, profile.account_id))
            original = PreciseEarningsDeposit.objects.get(income_transaction__order=order)
            self.assertEqual((original.income_percent, original.deposit_required, original.paid_before, original.paid_after),
                             (60, 840, 0 if index == 1 else 837, 837 if index == 1 else 840))
            profile.refresh_from_db()
            self.assertEqual((profile.deposit_paid, profile.deposit_paid_tail_hundredths),
                             (83, 7) if index == 1 else (84, 0))
            self.assertEqual(confirm_due_consumption(), 0)
        profile.refresh_from_db()
        seller.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((profile.deposit_paid, profile.deposit_paid_tail_hundredths), (84, 0))
        self.assertEqual((seller.balance, shop.balance, deposit_pool_balance(shop)), (1950, 2050, 1840))

        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'escort:view', 'escort:deposit_refund']
        role.save(update_fields=['permissions'])
        self.login(self.provider)
        summary = self.ok(self.client.get('/api/wallet/deposit/'))
        self.assertEqual((summary['deposit_paid'], summary['coin_units_per_coin']), (840, 100))
        apply_path = '/api/wallet/deposit-applications/'
        apply = {'amount': 840, 'coin_units_per_coin': 100, 'request_id': 'earnings-deposit-return'}
        application = self.ok(self.client.post(apply_path, apply, format='json'))
        self.assertEqual((application['status'], application['amount'], application['coin_units_per_coin']),
                         ('PENDING', 840, 100))
        self.assertEqual(self.ok(self.client.post(apply_path, apply, format='json'))['id'], application['id'])

        self.login(self.admin)
        return_path = f"/api/admin/deposit-applications/{application['id']}/process/"
        decision = {'request_id': 'earnings-deposit-return-payment', 'reason': '核对订单和收益后退还押金'}
        too_early = self.client.post(return_path, decision, format='json')
        self.assertEqual((too_early.data['code'], too_early.data['data']['wait_status']), (409, 'WAITING'), too_early.data)
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.post(f"{apply_path}{application['id']}/cancel/", {}))['status'], 'CANCELLED')
        after_wait = timezone.now() + timedelta(days=8)
        clock = mysql_settlement_time(after_wait) if connection.vendor == 'mysql' else patch(
            'django.utils.timezone.now', return_value=after_wait)
        with clock:
            self.login(self.admin)
            direct_path = f'/api/admin/escorts/{profile.pk}/deposit-refund/'
            partial = {'amount': 839, 'coin_units_per_coin': 100, 'reason': '审核后先退还部分押金',
                       'client_request_id': 'earnings-deposit-partial-return'}
            posting = PreciseEarningsDeposit.objects.filter(profile=profile, paid_before=0)
            posting.update(income_percent=59)
            denied = self.client.post(direct_path, partial, format='json')
            self.assertEqual(denied.data['code'], 409, denied.data)
            posting.update(income_percent=60)
            direct = self.ok(self.client.post(direct_path, partial, format='json'))
            self.assertEqual(direct['deposit_paid'], 1)
            again = self.client.post(direct_path, partial, format='json')
            self.assertEqual((again.data['errorCode'], again.data['fundResult']['data']), ('FUND_ALREADY_PROCESSED', direct))
            profile.refresh_from_db()
            self.assertEqual((profile.deposit_paid, profile.deposit_paid_tail_hundredths), (0, 1))
            exact = self.ok(self.client.get(f'/api/admin/escorts/{profile.pk}/'))
            self.assertTrue(exact['has_paid_deposit'])

            self.login(self.provider)
            tail = self.ok(self.client.post(apply_path, {**apply, 'amount': 1, 'request_id': 'earnings-deposit-tail'},
                                            format='json'))
            self.login(self.admin)
            return_path = f"/api/admin/deposit-applications/{tail['id']}/process/"
            returned = self.ok(self.client.post(return_path, decision, format='json'))
            self.assertEqual(self.ok(self.client.post(return_path, decision, format='json')), returned)
            tail_return = Transaction.objects.filter(pk=returned['refund_transaction_id'])
            tail_return.update(coin_units_per_coin=10)
            self.assertEqual(self.client.post(return_path, decision, format='json').data['code'], 409)
            tail_return.update(coin_units_per_coin=100)
        self.assertEqual(returned['status'], 'REFUNDED')
        refund = Transaction.objects.get(pk=returned['refund_transaction_id'])
        counterpart = Transaction.objects.get(deposit_pair=refund)
        self.assertEqual((refund.amount, refund.coin_units_per_coin, counterpart.amount, counterpart.coin_units_per_coin),
                         (1, 100, -1, 100))
        profile.refresh_from_db()
        seller.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual((profile.deposit_paid_hundredths, seller.balance, shop.balance, deposit_pool_balance(shop)),
                         (0, 2790, 1210, 1000))

    def test_legacy_earnings_deposit_application_keeps_its_amount_across_wallet_upgrade(self):
        from django.db import connection
        from common.mysql_test_support import mysql_settlement_time
        from wallet.club_rules import DEPOSIT_PERCENT_KEY, DEPOSIT_TARGET_KEY
        from wallet.models import DepositRefundApplication, get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        SystemConfig.objects.update_or_create(key=DEPOSIT_TARGET_KEY, defaults={
            'value': '{"cash_target": 40000, "earnings_target": 84, "version": 1}',
        })
        SystemConfig.objects.update_or_create(key=DEPOSIT_PERCENT_KEY, defaults={'value': '60'})
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'EARNINGS', 0
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.service.price, self.service.commission_rate = 150, 7
        self.service.save(update_fields=['price', 'commission_rate'])
        self.ok(self.recharge())
        self.login(self.boss)
        result = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': profile.account_id, 'support_contact_id': self.card.pk,
            'client_request_id': 'legacy-income-before-wallet-upgrade',
        }, format='json'))
        order = Order.objects.get(pk=result['id'])
        self.finish(order)
        self._approve_precise_report(order, self.provider)
        confirm_due_consumption()
        original = order.transactions.get(tx_type='DEPOSIT')
        self.assertEqual((original.amount, original.coin_units_per_coin), (-84, 10))

        self.login(self.provider)
        path = '/api/wallet/deposit-applications/'
        request = {'amount': 84, 'request_id': 'legacy-earnings-deposit-return'}
        old = self.ok(self.client.post(path, request, format='json'))
        seller = get_wallet(account=profile.account, user=self.provider)
        shop = get_platform_wallet()
        for wallet in (seller, shop):
            Wallet.objects.filter(pk=wallet.pk).update(coin_units_per_coin=100, balance=wallet.balance * 10)
        self.assertEqual(self.ok(self.client.post(path, request, format='json')), old)
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'escort:view', 'escort:deposit_refund']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        after_wait = timezone.now() + timedelta(days=8)
        clock = mysql_settlement_time(after_wait) if connection.vendor == 'mysql' else patch(
            'django.utils.timezone.now', return_value=after_wait)
        with clock:
            returned = self.ok(self.client.post(f"/api/admin/deposit-applications/{old['id']}/process/", {
                'request_id': 'legacy-deposit-refund-payout', 'reason': '按原申请退还已缴押金',
            }, format='json'))
        application = DepositRefundApplication.objects.get(pk=old['id'])
        self.assertEqual((application.amount, application.coin_units_per_coin), (84, 10))
        self.assertEqual((returned['amount'], application.refund_transaction.amount,
                          application.refund_transaction.coin_units_per_coin), (84, 840, 100))
        seller.refresh_from_db()
        shop.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual((seller.balance, shop.balance, profile.deposit_paid_hundredths), (1400, 100, 0))

    def test_open_aftersale_pauses_due_settlement_until_staff_resolves_it(self):
        order = self.new_order()
        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        self.login(self.boss)
        opened = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/',
                                           {'reason': '服务问题请核对'}, format='json'))
        self.make_historical(order, report)
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        self.assertIsNone(order.consumption_confirmed_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        self.login(self.admin)
        self.ok(self.client.post(f"/api/admin/aftersales/{opened['id']}/resolve/",
                                 {'resolution': '已与双方沟通确认'}, format='json'))
        self.assertEqual(confirm_due_consumption(), 1)
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 8000)
        self.login(self.boss)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((detail['aftersale_status'], detail['settlement_status']), ('RESOLVED', 'SETTLED'))

    def test_scan_skips_finalized_benefits_without_a_vip_confirmation(self):
        from orders.tests.factories import make_order

        stamp = timezone.now() - timedelta(days=4)
        terms = dict(status=Order.Status.COMPLETED, payment_status=Order.PaymentStatus.PAID,
                     settlement_mode=Order.SettlementMode.COMPLETION,
                     customer_account=self.accounts[self.boss.pk], completed_at=stamp, report_ready_at=stamp)
        finalized = make_order(self.boss, settled_at=stamp, funding_benefits_resolved_at=stamp, **terms)
        awaiting_benefits = make_order(self.boss, settled_at=stamp, **terms)
        awaiting_income = make_order(self.boss, funding_benefits_resolved_at=stamp, **terms)
        Order.objects.filter(pk__in=[finalized.pk, awaiting_benefits.pk, awaiting_income.pk]).update(service_clock_version=None)

        with patch('engagement.confirmation.process_order', return_value=False) as processor:
            confirm_due_consumption()

        self.assertEqual(processor.call_args_list, [call(awaiting_benefits.pk), call(awaiting_income.pk)])

    def test_service_settlement_waits_for_both_overlapping_clocks(self):
        order = self.new_order()
        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))

        # The service finished over 72 hours ago, but the valid report was
        # submitted recently. Income and consumption both still wait for the
        # report freeze to end, rather than starting a second freeze later.
        Order.objects.filter(pk=order.pk).update(completed_at=timezone.now() - timedelta(hours=74))
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        self.assertIsNone(order.consumption_confirmed_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        self.login(self.boss)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertNotEqual(detail['settlement_status'], 'SETTLED')
        self.assertIsNone(detail['consumption_confirmed_at'])
        self.assertIsNotNone(detail['consumption_ready_at'])
        self.login(self.provider)
        provider_detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertNotEqual(provider_detail['settlement_status'], 'SETTLED')
        self.assertIsNone(provider_detail['consumption_confirmed_at'])
        self.login(self.admin)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertNotEqual(detail['settlement_status'], 'SETTLED')
        self.assertIsNone(detail['consumption_confirmed_at'])

        # Later both clocks are due; the scan settles and confirms once.
        historical = timezone.now() - timedelta(hours=73)
        ProviderReport.objects.filter(pk=report.pk).update(submitted_at=historical)
        report.refresh_from_db()
        from engagement.test_confirmation_realtime import attest_legacy_report
        attest_legacy_report(order, report, submitted_at=historical)
        self.assertEqual(confirm_due_consumption(), 1)
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.consumption_confirmed_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 8000)
        self.assertEqual(order.transactions.filter(tx_type='INCOME', amount=8000).count(), 1)
        self.assertEqual(ConsumptionConfirmation.objects.filter(order=order).count(), 1)
        self.login(self.boss)
        self.assertIsNotNone(self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['consumption_confirmed_at'])
        self.login(self.admin)
        self.assertIsNotNone(self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['consumption_confirmed_at'])


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False, PLATFORM_IDENTITY_ENABLED=True,
                   ALLOWED_HOSTS=['*'], KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class CompensationApprovalRaceTest(APITransactionTestCase):
    setUp = MaturedSettlementRealTest.setUp
    ok = MaturedSettlementRealTest.ok
    login = MaturedSettlementRealTest.login
    _prepare_settled_income_adjustment = MaturedSettlementRealTest._prepare_settled_income_adjustment
    _selected_two_person_order = MaturedSettlementRealTest._selected_two_person_order
    _approve_precise_report = MaturedSettlementRealTest._approve_precise_report
    _aftersale_finance_client = MaturedSettlementRealTest._aftersale_finance_client

    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_approval_returns_one_pair(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connections

        order, provider, _, _, _, _, _, pending = self._prepare_settled_income_adjustment(compensation=True)
        slug, client, _ = self._aftersale_finance_client()
        buyer = Wallet.objects.get(account_id=order.customer_account_id)
        before = buyer.balance
        gate = Barrier(2, timeout=20)

        def approve():
            try:
                finance = APIClient(**client.defaults)
                gate.wait()
                return self.ok(finance.post(f'/api/admin/platform/aftersale-compensations/{slug}/{pending["id"]}/review',
                    {'decision': 'APPROVE', 'reason': '原服务赔付', 'client_request_id': 'concurrent-award'}, format='json'))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            first, second = [job.result(timeout=40) for job in [pool.submit(approve), pool.submit(approve)]]
        self.assertEqual(first, second)
        buyer.refresh_from_db(); provider.refresh_from_db()
        self.assertEqual((provider.balance, buyer.balance), (1095, before + 300))
