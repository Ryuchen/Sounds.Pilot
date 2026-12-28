"""One original main refund with the other seat's paid add-on retained."""
import json
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.db.models import Q
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from engagement.models import DefaultPaymentSource
from engagement.tasks import confirm_due_consumption
from orders.models import (
    AfterSale, GameCategory, NegotiationExecution, NegotiationProposal, Order, OrderAddonPayment,
    OrderAddonRefund, OrderFinancialLock, OrderRefund, ServiceAddonConfiguration, ServiceAddonPriceOption,
)
from orders.platform_service_fee_models import PlatformServiceFeeReversal
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from orders.tests import test_platform_service_fee as fee
from stores.context import store_context
from stores.db import transaction
from stores.models import Store, StoreDomain
from support.models import SupportContactCard
from wallet.models import ProviderReport, SystemConfig, Transaction, WALLET_COIN_UNITS_KEY, Wallet, get_platform_wallet
from wallet.settlement_clocks import CONFIG_KEY
from wallet.services import get_wallet
from common.test_pk_alignment import align_store_pks_method


@skipUnless({'default', 'store_a', 'store_b'} <= settings.DATABASES.keys(), 'Requires two isolated stores')
@override_settings(
    ISOLATED_CONTROL_PLANE=True, STORE_DATABASE_ALIASES=('store_a', 'store_b'),
    ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
    LEGACY_FORCE_AUTH_COMPAT=False, PLATFORM_IDENTITY_ENABLED=True, PROVIDER_WECHAT_GATE_ENABLED=True,
    LICENSE_ACCOUNT_ADMISSION_ENABLED=True, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
    BOSS_FUNDING_SELECTION_ENABLED=False, WALLET_HUNDREDTHS_API_ENABLED=True,
    NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
    ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, REQUIRE_RECHARGE_PROOF=True, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
    PLATFORM_SYSTEM_USERNAME='native-team-fee-test-system', CELERY_TASK_ALWAYS_EAGER=False,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class NativeTeamAddonMainRefundTest(APITransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    reset_sequences = True
    ok = flow.ReleaseFlowTest.ok
    authorize_store = fee.PlatformServiceFeeTests.authorize_store

    @classmethod
    def setUpClass(cls):
        for alias in cls.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        super().setUpClass()

    def setUp(self):
        media = self.enterContext(TemporaryDirectory())
        domains = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media, STORE_DOMAIN_INDEX_DIR=domains))
        self.start = timezone.make_aware(datetime(2026, 12, 15, 10))
        self.routes = {}
        for slug, host, alias, prefix in (
            ('shenglang', 'sl.esports.club', 'store_a', 'SL'),
            ('xinan', 'xa.esports.club', 'store_b', 'XA'),
        ):
            store, _ = Store.objects.update_or_create(slug=slug, defaults={
                'name': slug, 'entity_prefix': prefix, 'database_alias': alias,
                'status': Store.Status.ACTIVE, 'initialized_at': self.start - timedelta(days=2),
            })
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            self.routes[slug] = store, host

    @staticmethod
    def client_for(host, account):
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def purchase(self, store, host):
        with store_context(store):
            from engagement.services import config
            config()
            self.store = store
            with flow.settlement_time(self.start):
                self.authorize_store()
                SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
                SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={'value': json.dumps({
                    'aftersale_hours': 1, 'income_freeze_hours': 0, 'version': 1,
                })})
                boss = get_or_create_account_for_legacy_user(make_user())
                staff_user = make_console_user(['wallet:recharge', 'report:view', 'report:audit',
                    'order:dispatch', 'order:view', 'order:refund', 'order:settle', 'support:edit',
                    'order:platform_fee_view'])
                staff = get_or_create_account_for_legacy_user(staff_user)
                staff_user.admin_membership.account = staff
                staff_user.admin_membership.save(update_fields=['account'])
                boss_client, staff_client = self.client_for(host, boss), self.client_for(host, staff)
                category = GameCategory.objects.create(name='原付款隔离复核')
                service = make_service(price=150, commission_rate=7, game_category=category,
                    billing_provider_count=2, fulfillment_provider_count=2)
                addon = make_service(name='第二席独立加购', game_category=category, is_addon=True)
                option = ServiceAddonConfiguration.objects.create(
                    service=service, addon=addon, enabled=True, condition_mode='NONE', version=1)
                ServiceAddonPriceOption.objects.create(configuration=option, unit='HOUR', price=110)
                card = SupportContactCard.objects.create(name='售后经办', staff_account=staff,
                    wecom_corp_id='wwtest', wecom_service_url='https://work.weixin.qq.com/kfid/kf-test')
                actors = []
                for number in (1, 2):
                    user = make_provider(deposit_mode='CASH', wechat_avatar_verified_at=self.start)
                    account = get_or_create_account_for_legacy_user(user)
                    account.openid, account.is_openid_bound = f'isolated-0754-{number}', True
                    account.save(update_fields=['openid', 'is_openid_bound'])
                    profile = user.escort_profile
                    profile.account, profile.deposit_paid = account, profile.effective_deposit_required
                    profile.save(update_fields=['account', 'deposit_paid'])
                    profile.service_items.add(service)
                    self.assertEqual(profile.wechat_acceptance_error(), '')
                    self.assertEqual(get_wallet(account=account, user=user).coin_units_per_coin, 100)
                    actors.append((account, self.client_for(host, account)))
                self.assertEqual(get_platform_wallet().coin_units_per_coin, 100)
                for number, amount in enumerate((3000, 5000), 1):
                    request = f'native-team-0754-recharge-{number}'
                    self.ok(staff_client.post('/api/admin/wallets/recharge/', {
                        'account_id': boss.pk, 'amount': amount, 'gift_amount': 0, 'coin_units_per_coin': 100,
                        'trade_no': request, 'proof_image': flow.screenshot(), 'client_request_id': request,
                    }, format='multipart'))
                chosen = [account.pk for account, _ in actors]
                posted = self.ok(boss_client.post('/api/orders/create/', {
                    'service_id': service.pk, 'provider_ids': chosen, 'support_contact_id': card.pk,
                    'client_request_id': 'native-team-0754-main', 'coin_units_per_coin': 100, 'expected_amount': 3000,
                }, format='json'))
                order = Order.objects.get(pk=posted['id'])
                self.assertEqual(order._state.db, store.database_alias)
                base = f'/api/orders/orders/{order.pk}/'
                for _, player in actors:
                    self.ok(player.post(base + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
                main = order.precise_settlement.payment
                self.assertEqual((main.order_id, main.amount, main.coin_units_per_coin), (order.pk, -3000, 100))
                self.assertEqual(list(order.precise_settlement.shares.order_by('provider_account_id').values_list(
                    'provider_account_id', 'settlement_base', 'commission_rate', 'provider_income')),
                    [(account_id, 1500, 7, 1395) for account_id in chosen])

            with flow.settlement_time(self.start + timedelta(minutes=10)):
                intent = self.ok(boss_client.post(base + 'addons/intents/', {
                    'addon_id': addon.pk, 'provider_account_id': chosen[1], 'unit': 'HOUR', 'quantity': 1,
                    'configuration_version': 1, 'request_id': 'native-team-0754-addon',
                    'expected_amount': 1100, 'coin_units_per_coin': 100,
                    'gift_balance_amount': 0, 'compensation_balance_amount': 0,
                }, format='json'))
                pay = base + f'addons/intents/{intent["id"]}/pay/'
                receipt = self.ok(boss_client.post(pay, {}, format='json'))
                self.assertEqual(self.ok(boss_client.post(pay, {}, format='json')), receipt)
                paid = OrderAddonPayment.objects.select_related('intent__segment', 'buyer_transaction').get(
                    pk=receipt['payment_id'])
                debit = paid.buyer_transaction
                self.assertEqual((debit.amount, debit.coin_units_per_coin, debit.wallet_id, paid.intent.provider_id),
                                 (-1100, 100, main.wallet_id, chosen[1]))
                self.assertNotEqual(debit.pk, main.pk)
                self.assertEqual((paid.intent.order_id, paid.intent.segment.provider_account_id),
                                 (order.pk, chosen[1]))
                self.assertEqual(Wallet.objects.get(pk=main.wallet_id).balance, 3900)
                return order, paid, boss_client, staff_client, actors

    @staticmethod
    def ledger(order, paid):
        order.refresh_from_db()
        main = order.precise_settlement.payment
        return {
            'order': (order.status, order.payment_status, order.settled_at),
            'seats': list(order.providers.order_by('provider_account_id').values_list(
                'provider_account_id', 'released_at', 'settled_at')),
            'segments': list(order.original_attribution.segments.order_by('slot').values_list(
                'id', 'provider_account_id', 'released_at')),
            'wallets': list(Wallet.objects.order_by('pk').values_list('id', 'balance', 'frozen_amount')),
            'transactions': list(Transaction.objects.filter(Q(order=order) | Q(pk=paid.buyer_transaction_id))
                .order_by('pk').values_list('id', 'tx_type', 'wallet_id', 'amount', 'coin_units_per_coin', 'created_at')),
            'main_sources': list(DefaultPaymentSource.objects.filter(snapshot__order=order).order_by('pk').values_list(
                'allocation__lot_id', 'kind', 'amount', 'refunded_amount')),
            'addon_sources': list(paid.allocations.order_by('pk').values_list(
                'lot_id', 'kind', 'amount', 'refunded_amount')),
            'payment_ids': (main.pk, paid.pk, paid.buyer_transaction_id),
            'main_refunds': order.refund_records.count(),
            'addon_refunds': OrderAddonRefund.objects.filter(payment__intent__order=order).count(),
            'executions': NegotiationExecution.objects.filter(proposal__case__order=order).count(),
            'fees': order.platform_service_fees.count(),
            'reversals': PlatformServiceFeeReversal.objects.filter(accrual__order=order).count(),
        }

    def submit_report(self, order, staff, actor, *, needs_completion_image=False):
        account, player = actor
        report = ProviderReport.objects.get(order=order, provider_account=account)
        path = f'/api/wallet/reports/{report.pk}/'
        if needs_completion_image:
            self.ok(player.post(path + 'images/', {
                'kind': 'COMPLETION', 'image': flow.screenshot(),
            }, format='multipart'))
        self.ok(player.post(path + 'images/', {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(player.post(path + 'submit/', {}, format='json'))
        self.ok(staff.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))

    def complete_unaffected(self, order, player):
        self.ok(player.post(f'/api/orders/orders/{order.pk}/complete/',
                            {'completion_image': flow.screenshot()}, format='multipart'))

    @align_store_pks_method
    def test_refund_first_seat_and_keep_other_seat_paid_addon(self):
        target, host = self.routes['shenglang']
        other, other_host = self.routes['xinan']
        order, paid, boss, staff, actors = self.purchase(target, host)
        other_order, other_paid, _, other_staff, _ = self.purchase(other, other_host)
        self.assertEqual((order.pk, paid.pk), (other_order.pk, other_paid.pk))
        with store_context(other):
            other_before = self.ledger(other_order, other_paid)
        self.addCleanup(self.assert_other_ledger, other, other_order, other_paid, other_before)

        at = self.start + timedelta(minutes=20)
        first, unaffected = (account.pk for account, _ in actors)
        private = f'/api/orders/orders/{order.pk}/negotiation-proposal/'
        query = {'refund_units': 200, 'coin_units_per_coin': 100}
        term = {'account_id': first, 'original_income_units': 1395, 'retained_units': 1195,
                'burden_units': 200, 'additional_units': 0}

        with store_context(target), flow.settlement_time(at):
            main = order.precise_settlement.payment_id
            case = self.ok(staff.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order.pk, 'affected_provider_account_ids': [first],
                'reason': '第一席结束服务，第二席保留加购', 'client_request_id': 'native-team-0754-case',
            }, format='json'))
            original_case = AfterSale.objects.get(pk=case['id'])
            self.assertEqual((original_case.affected_provider_account_ids, original_case.addon_payment_id), ([first], None))
            path = f'/api/admin/aftersales/{original_case.pk}/'
            preview_route, proposal_route = path + 'negotiation-preview/', path + 'negotiation-proposal/'
            proposal_body = {**query, 'expected_version': 0, 'request_id': 'native-team-0754-proposal',
                'explanation': '从第一席原主单待结中退回 2 店币',
                'provider_terms': [{'account_id': first, 'retained_units': 1195}]}
            before = self.ledger(order, paid)
            self.assertEqual(before['order'], ('IN_SERVICE', 'PAID', None))
            main_lot, addon_lot = before['main_sources'][0][0], before['addon_sources'][0][0]
            self.assertNotEqual(main_lot, addon_lot)
            self.assertEqual(before['main_sources'], [(main_lot, 'PREPAID', 3000, 0)])
            self.assertEqual(before['addon_sources'], [(addon_lot, 'PREPAID', 1100, 0)])

            wrong_host = staff.get(preview_route, query, HTTP_HOST=other_host)
            wrong_token = other_staff.post(proposal_route, proposal_body, format='json', HTTP_HOST=host)
            self.assertEqual((wrong_host.status_code, wrong_token.status_code), (401, 401))
            self.assertEqual((wrong_host['X-Store-Slug'], wrong_token['X-Store-Slug']), (other.slug, target.slug))
            wrong_role = actors[1][1].get(preview_route, query)
            self.assertEqual(wrong_role.status_code, 403)
            preview = staff.get(preview_route, query)
            self.assertEqual(self.ledger(order, paid), before)
            proposed = staff.post(proposal_route, proposal_body, format='json')
            if preview.status_code == 400 or proposed.status_code == 400:
                gate = '当前双陪百分位订单的原指定席位或资金待核对'
                self.assertEqual((preview.status_code, proposed.status_code), (400, 400))
                self.assertEqual((preview.data['msg'], proposed.data['msg']), (gate, gate))
                self.assertEqual(self.ledger(order, paid), before)
                self.assertFalse(NegotiationProposal.objects.filter(case=original_case).exists())
                self.assertIsNone(self.ok(actors[0][1].get(private)))
                self.assertEqual(actors[1][1].get(private).status_code, 404)
                with store_context(other):
                    other_after = self.ledger(other_order, other_paid)
                self.assertEqual(other_after, other_before)
                print('NATIVE_PAID_ADDON_MAIN_REFUND_BASELINE ' + json.dumps({
                    'store': target.slug, 'order': order.order_no, 'case': case['id'],
                    'other_store': other.slug, 'other_order': other_order.order_no, 'at': at,
                    'preview': (preview.status_code, preview.data['msg']),
                    'proposal': (proposed.status_code, proposed.data['msg']),
                    'auth': [wrong_host.status_code, wrong_token.status_code, wrong_role.status_code],
                    'before': before, 'after': self.ledger(order, paid),
                    'other_before': other_before, 'other_after': other_after,
                }, default=str, ensure_ascii=False))
                self.fail('已付加购仍拦截原生主单首退。已核两店账本，主退目标尚未达到。')

            quote = self.ok(preview)
            self.assertEqual((quote['refund_units'], quote['rounding_to_store_units'], quote['provider_terms']),
                             (200, 0, [term]))
            proposal = self.ok(proposed)
            self.assertEqual(self.ok(staff.post(proposal_route, proposal_body, format='json')), proposal)
            self.assertEqual(self.ok(actors[0][1].get(private))['provider_terms'], [term])
            self.assertEqual(self.ok(boss.get(private))['provider_terms'], [term])
            self.assertEqual(actors[1][1].get(private).status_code, 404)
            agreement = {'proposal_id': proposal['id'], 'accepted': True}
            self.assertEqual(actors[1][1].post(private, agreement, format='json').status_code, 404)
            self.ok(boss.post(private, agreement, format='json'))
            self.ok(actors[0][1].post(private, agreement, format='json'))
            execute = path + 'negotiation-execution/'
            args = {'proposal_id': proposal['id'], 'client_request_id': 'native-team-0754-execute'}
            self.assertEqual(actors[1][1].post(execute, args, format='json').status_code, 403)
            self.assertEqual(self.ledger(order, paid), before)

            connection = connections[target.database_alias]
            locks = []

            def observe_locks(run, sql, params, many, context):
                for model in (Order, OrderFinancialLock):
                    if ('FOR UPDATE' in sql.upper() and connection.ops.quote_name(model._meta.db_table) in sql
                            and context['connection'].in_atomic_block):
                        locks.append(model)
                return run(sql, params, many, context)

            # OrderRefund's historical default captures the unpatched clock on import.
            with (connection.execute_wrapper(observe_locks),
                  patch.object(OrderRefund._meta.get_field('created_at'), '_get_default', return_value=at)):
                receipt = self.ok(staff.post(execute, args, format='json'))
            if connection.vendor == 'mysql':
                self.assertIn(Order, locks)
                self.assertIn(OrderFinancialLock, locks)
                self.assertLess(locks.index(Order), locks.index(OrderFinancialLock))
            self.assertEqual(self.ok(staff.get(execute, args)), receipt)
            self.assertEqual(self.ok(staff.post(execute, args, format='json')), receipt)
            posting = NegotiationExecution.objects.select_related('refund', 'customer_transaction').get(
                proposal_id=proposal['id'])
            credit = posting.customer_transaction
            self.assertEqual((credit.order_id, credit.wallet_id, credit.tx_type, credit.amount,
                              credit.coin_units_per_coin, credit.balance_before, credit.balance_after),
                             (order.pk, order.precise_settlement.payment.wallet_id, 'REFUND', 200, 100, 3900, 4100))
            self.assertEqual((posting.refund.customer_transaction_id, receipt['customer_transaction_id'],
                              receipt['refund_units']), (credit.pk, credit.pk, 200))
            share = posting.shares.get()
            self.assertEqual((share.account_id, share.pending_deduction, share.retained_income,
                              share.wallet_deduction, share.deposit_deduction, share.coin_units_per_coin),
                             (first, 200, 1195, 0, 0, 100))
            returned = self.ledger(order, paid)
            self.assertEqual(returned['order'], ('IN_SERVICE', 'PARTIALLY_REFUNDED', None))
            self.assertEqual(returned['main_sources'], [(main_lot, 'PREPAID', 3000, 200)])
            self.assertEqual(returned['addon_sources'], before['addon_sources'])
            self.assertEqual(returned['payment_ids'], before['payment_ids'])
            self.assertEqual(returned['seats'][1], before['seats'][1])
            self.assertEqual(returned['segments'][1], before['segments'][1])
            self.assertTrue(order.providers.filter(provider_account_id=first, released_at__isnull=False).exists())
            self.assertEqual((returned['main_refunds'], returned['addon_refunds'], returned['executions'],
                              returned['fees'], returned['reversals']), (1, 0, 1, 0, 0))

        with store_context(target), flow.settlement_time(self.start + timedelta(minutes=45)):
            self.complete_unaffected(order, actors[1][1])
            self.submit_report(order, staff, actors[0], needs_completion_image=True)
            self.submit_report(order, staff, actors[1])

        with store_context(target), flow.settlement_time(self.start + timedelta(hours=2)):
            confirm_due_consumption()
            self.assertEqual(confirm_due_consumption(), 0)
            order.refresh_from_db()
            self.assertIsNotNone(order.settled_at)
            balances = dict(Wallet.objects.filter(account_id__in=[first, unaffected]).values_list('account_id', 'balance'))
            self.assertEqual(balances, {first: 1195, unaffected: 2418})
            self.assertEqual(Wallet.objects.get(pk=credit.wallet_id).balance, 4100)
            payout = paid.settlements.get()
            self.assertEqual((payout.segment_id, payout.income_transaction.wallet.account_id,
                              payout.income_transaction.amount, payout.shop_income_transaction.amount),
                             (paid.intent.segment_id, unaffected, 1023, 77))
            self.assertCountEqual(order.transactions.filter(tx_type='SHOP_INCOME').values_list('amount', flat=True),
                                  [210, 77])
            fee_rows = {row.payment_id: row for row in order.platform_service_fees.all()}
            self.assertEqual({
                payment: (fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths, fee.rate_bps, fee.status)
                for payment, fee in fee_rows.items()
            }, {main: (3000, 2800, 28, 100, 'ACCRUED'),
                paid.buyer_transaction_id: (1100, 1100, 11, 100, 'ACCRUED')})
            self.assertEqual(fee_rows[paid.buyer_transaction_id].addon_settlement_id, payout.pk)
            detail = self.ok(staff.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            self.assertEqual({row['payment_id']: row['fee_coin_hundredths'] for row in detail['items']},
                             {main: 28, paid.buyer_transaction_id: 11})
            period = self.ok(staff.get('/api/admin/orders/platform-service-fees/', {'month': '2026-12'}))
            self.assertEqual((period['status'], period['accrued_coin_hundredths'], period['reversed_coin_hundredths'],
                              period['net_coin_hundredths']), ('VERIFIED', 39, 0, 39))
            final = self.ledger(order, paid)
            self.assertEqual(self.ok(staff.get(execute, args)), receipt)
            self.assertEqual(self.ok(staff.post(execute, args, format='json')), receipt)
            self.assertEqual(self.ledger(order, paid), final)
            self.assertEqual((final['main_refunds'], final['addon_refunds'], final['executions'],
                              final['fees'], final['reversals']), (1, 0, 1, 2, 0))
            print('NATIVE_PAID_ADDON_MAIN_REFUND_SETTLED ' + json.dumps({
                'store': target.slug, 'order': order.order_no, 'receipt': receipt, 'balances': balances,
                'refund_credit': credit.pk, 'settlement': payout.pk, 'fee_items': detail['items'],
                'month': period, 'locks': [model._meta.db_table for model in locks],
                'before': before, 'after_refund': returned, 'after_settlement': final,
            }, default=str, ensure_ascii=False))

    @override_settings(PLATFORM_SYSTEM_USERNAME='native-team-fee-test-period-system')
    def test_retained_addon_fee_before_later_main_settlement(self):
        self.start = timezone.make_aware(datetime(2026, 12, 31, 20))
        store, host = self.routes['shenglang']
        order, paid, boss, staff, (first, second) = self.purchase(store, host)
        private = f'/api/orders/orders/{order.pk}/negotiation-proposal/'
        month_path = '/api/admin/orders/platform-service-fees/'
        refund_at = self.start + timedelta(minutes=20)
        addon_at = self.start + timedelta(hours=2)
        main_at = self.start + timedelta(hours=4, minutes=5)

        def monthly_totals():
            return [self.ok(staff.get(month_path, {'month': month})) for month in ('2026-12', '2027-01')]

        def amounts(rows):
            self.assertEqual([(row['reversed_coin_hundredths'], row['pending_refund_order_ids']) for row in rows],
                             [(0, []), (0, [])])
            return [(row['status'], row['net_coin_hundredths'], row['pending_accrual_order_ids']) for row in rows]

        with store_context(store), flow.settlement_time(refund_at):
            case = self.ok(staff.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order.pk, 'affected_provider_account_ids': [first[0].pk],
                'reason': '第一席首退，另一席保留加购', 'client_request_id': 'native-team-period-case',
            }, format='json'))
            path = f'/api/admin/aftersales/{case["id"]}/'
            proposal = self.ok(staff.post(path + 'negotiation-proposal/', {
                'refund_units': 200, 'coin_units_per_coin': 100, 'expected_version': 0,
                'request_id': 'native-team-period-proposal', 'explanation': '从第一席主单待结返还 2 店币',
                'provider_terms': [{'account_id': first[0].pk, 'retained_units': 1195}],
            }, format='json'))
            for client in (boss, first[1]):
                self.ok(client.post(private, {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
            execute = path + 'negotiation-execution/'
            request = {'proposal_id': proposal['id'], 'client_request_id': 'native-team-period-execute'}
            with patch.object(OrderRefund._meta.get_field('created_at'), '_get_default', return_value=refund_at):
                refund = self.ok(staff.post(execute, request, format='json'))
            refund_credit = order.transactions.get(pk=refund['customer_transaction_id'])
            self.assertEqual((refund_credit.amount, refund_credit.created_at), (200, refund_at))

        with store_context(store), flow.settlement_time(self.start + timedelta(minutes=45)):
            self.complete_unaffected(order, second[1])
            self.submit_report(order, staff, second)

        with store_context(store), flow.settlement_time(addon_at):
            confirm_due_consumption()
            order.refresh_from_db()
            self.assertIsNone(order.settled_at)
            december = ('VERIFIED', 11, [])
            self.assertEqual(amounts(monthly_totals()), [december, ('VERIFIED', 0, [])])
            payout = paid.settlements.get()
            self.assertEqual((payout.income_transaction.amount, payout.settled_at), (1023, addon_at))

        with store_context(store), flow.settlement_time(main_at):
            self.submit_report(order, staff, first, needs_completion_image=True)
            confirm_due_consumption()
            main_id = order.precise_settlement.payment_id
            a_credit = order.transactions.get(tx_type='INCOME', wallet__account_id=first[0].pk)
            self.assertEqual(a_credit.created_at, main_at)
            fees = {row.payment_id: (row.settled_at, row.net_original_coin_hundredths, row.fee_coin_hundredths)
                    for row in order.platform_service_fees.all()}
            self.assertEqual(fees, {main_id: (main_at, 2800, 28), paid.buyer_transaction_id: (addon_at, 1100, 11)})
            clean = [december, ('VERIFIED', 28, [])]
            review = ('REVIEW', None, [order.pk])
            self.assertEqual(amounts(monthly_totals()), clean)

            ledger_before = self.ledger(order, paid)
            cases = (
                ('later_main_income', a_credit.pk, {'coin_units_per_coin': 10}, [december, review]),
                ('addon_original_debit', paid.buyer_transaction_id, {'coin_units_per_coin': 10}, [review, review]),
                ('addon_income', payout.income_transaction_id, {'coin_units_per_coin': 10}, [review, review]),
                ('main_income_crosses_cutoff', a_credit.pk, {'created_at': addon_at}, [review, review]),
            )
            for label, tx_id, fault, expected in cases:
                with self.subTest(label=label), transaction.atomic():
                    Transaction.objects.filter(pk=tx_id).update(**fault)
                    actual = amounts(monthly_totals())
                    print('D132_FEE_PERIOD ' + json.dumps({
                        'order': order.order_no, 'case': label, 'transaction': tx_id, 'months': actual,
                        'refund_credit': refund_credit.pk, 'original_payments': [main_id, paid.buyer_transaction_id],
                    }, ensure_ascii=False))
                    self.assertEqual(actual, expected)
                    if label == 'later_main_income':
                        self.assertEqual(staff.get(execute, request).status_code, 400)
                        self.assertEqual(staff.post(execute, request, format='json').status_code, 400)
                    transaction.set_rollback(True)

            self.assertEqual(amounts(monthly_totals()), clean)
            self.assertEqual(self.ok(staff.get(execute, request)), refund)
            self.assertEqual(self.ok(staff.post(execute, request, format='json')), refund)
            self.assertEqual(self.ledger(order, paid), ledger_before)

    def assert_other_ledger(self, store, order, paid, before):
        with store_context(store):
            self.assertEqual(self.ledger(order, paid), before)
