from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from common.mysql_test_support import require_disposable_mysql
from engagement.confirmation import process_order
from orders.models import (GameCategory, Order, OrderAddonFundingReleaseRun, OrderAddonHandover,
    OrderAddonPayment, OrderAddonSettlement, OrderProvider, ServiceAddonConfiguration, ServiceAddonPriceOption)
from orders.points_funding_evidence import verify_order_funding
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_escort_level, make_provider, make_service, make_user
from stores.context import store_context
from stores.models import StoreDomain
from wallet.models import ProviderReport, Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys()
            and connections['store_a'].vendor == 'mysql', 'Requires isolated control and two MySQL stores')
class OrdinaryAddonReturnCutoverMySQLTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def test_returned_and_untouched_addons_settle_once_after_cutover(self):
        from stores.test_platform_pass_repayment import PlatformPassRepaymentTests

        stores = self._scenario()
        finance = PlatformPassRepaymentTests(methodName='test_scoped_registration_and_cross_store_duplicate')
        with patch('wallet.test_wallet_precision_audit.WalletPrecisionAuditTests.make_stores', return_value=stores):
            finance.setUp()
        self.addCleanup(finance.doCleanups)
        with store_context(stores[0]):
            self._exercise(self._release_fixture(), finance)

    def _scenario(self, **overrides):
        from orders.tests.test_ordinary_refund_without_addon_funding import OrdinaryRefundWithoutAddonFundingTest
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        scenario = {**OrdinaryRefundWithoutAddonFundingTest._overridden_settings,
            'ORDINARY_SERVICE_FUNDING_ENABLED': True, 'ORDINARY_FOLLOWUP_MYSQL_ENABLED': True,
            'NEGOTIATION_FOLLOWUP_ENABLED': True, 'RECEIPT_USAGE_LEDGER_ENABLED': True,
            'SERVICE_POINTS_CHECKOUT_TESTING': False, 'SERVICE_ORDINARY_FUNDING_TESTING': False,
            'SERVICE_POINTS_FUNDING_TESTING': False, 'ADDON_PAYMENT_INTERNAL_TESTING': False,
            'ADDON_ORDER_FUNDING_INTERNAL_TESTING': False, 'ADDON_SETTLEMENT_INTERNAL_TESTING': False,
            'ADDON_REFUND_EXECUTION_INTERNAL_TESTING': False, 'ADDON_HANDOVER_INTERNAL_TESTING': False,
            'ADDON_COMPLETION_INTERNAL_TESTING': False, 'ORDINARY_REFUNDED_ADDON_FUNDING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_NO_ADDON_FUNDING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_SETTLEMENT_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_PERSON_POSTING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_FINALIZE_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_RELEASE_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_COMPLETION_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_HANDOVER_FUNDING_INTERNAL_TESTING': False,
            'STORE_DOMAIN_INDEX_DIR': self.enterContext(TemporaryDirectory()),
            'ALLOWED_HOSTS': ['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
            'WALLET_HUNDREDTHS_API_ENABLED': True, 'WALLET_BOOK_WRITE_GATE_ENABLED': False}
        self.enterContext(override_settings(**(scenario | overrides)))
        stores = WalletPrecisionAuditTests.make_stores(self)
        for store, host in zip(stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        return stores

    def _release_fixture(self):
        from orders.tests.test_ordinary_addon_production_refund import OrdinaryAddonProductionRefundMySQLRaceTest

        fixture = OrdinaryAddonProductionRefundMySQLRaceTest(
            methodName='test_concurrent_single_addon_completion_confirmation')
        fixture.client = APIClient(HTTP_HOST='sl.esports.club')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_post_refund_transfer_receipts_are_bound_to_the_original_facts(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, local

        from club_accounts.tokens import issue_account_tokens
        from console.grab_config import save_grab_window
        from orders import ordinary_transfer_receipt
        from orders.models import (NegotiationExecutionShare, OrderOriginalShareTransfer,
                                   OrderParticipationSegment, OrderTransferSeat, OrdinaryPostRefundTransferRevision)
        from wallet.models import IdempotencyKey, Transaction

        stores = self._scenario(ORDINARY_TRANSFER_REFUND_MYSQL_ENABLED=True, SEGMENT_REPORT_ENABLED=True,
            SEGMENT_SETTLEMENT_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True)
        with store_context(stores[0]):
            save_grab_window(30, 0, lambda *args: None)
            fixture = self._release_fixture()
            client, login = fixture.client, fixture.login
            staff, closed = (fixture.accounts[user.pk] for user in (fixture.admin, fixture.provider))
            role = fixture.admin.admin_membership.roles.first()
            role.permissions = [*role.permissions, 'support:edit']
            role.save(update_fields=['permissions'])
            game = GameCategory.objects.create(name='主退后转单凭证')
            service = fixture.service
            service.game_category, service.commission_policy = game, 'FUN'
            service.billing_provider_count = service.fulfillment_provider_count = 2
            service.save()
            fixture.provider.escort_profile.service_items.add(service)

            def provider():
                user = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
                account = get_or_create_account_for_legacy_user(user)
                fixture.accounts[user.pk] = account
                profile = user.escort_profile
                profile.account, profile.deposit_business_cycle = account, account.business_cycle
                profile.level = make_escort_level(commission_rate=40)
                profile.save(update_fields=['account', 'deposit_business_cycle', 'level'])
                profile.service_items.add(service)
                return user, account

            def post(path, body, actor=None):
                if actor is not None:
                    login(actor)
                return fixture.ok(client.post(path, body, format='json'))

            outgoing_user, outgoing = provider()
            incoming_user, incoming = provider()
            addon = make_service(name='转单前已付款加购', game_category=game, is_addon=True)
            config = ServiceAddonConfiguration.objects.create(service=service, addon=addon, enabled=True,
                condition_mode='NONE', conditions='', version=1)
            ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=1000)
            fixture.ok(fixture.recharge())
            fixture.ok(fixture.recharge(trade_no='transfer-proof-recharge-2', request_id='transfer-proof-recharge-2'))

            def start_order(number):
                order_id = post('/api/orders/create/', {'service_id': service.pk,
                    'provider_ids': [closed.pk, outgoing.pk], 'gift_balance_amount': 1000,
                    'support_contact_id': fixture.card.pk, 'client_request_id': number}, fixture.boss)['id']
                url = f'/api/orders/orders/{order_id}/'
                for user in (fixture.provider, outgoing_user):
                    login(user)
                    fixture.ok(client.post(url + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
                return Order.objects.get(pk=order_id), url

            order, order_url = start_order('transfer-proof-order')
            intents = order_url + 'addons/intents/'
            intent = post(intents, {'addon_id': addon.pk, 'unit': 'HOUR', 'quantity': 1, 'configuration_version': 1,
                'provider_account_id': outgoing.pk, 'request_id': 'transfer-proof-addon', 'expected_amount': 1000,
                'gift_balance_amount': 0, 'compensation_balance_amount': 0}, fixture.boss)
            payment = OrderAddonPayment.objects.get(pk=post(f"{intents}{intent['id']}/pay/", {})['payment_id'])
            ticket = post(f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/handovers/', {
                'request_id': 'transfer-proof-handover', 'target_provider_account_id': closed.pk, 'retained_basis_raw': 100,
                'completed_work': '原陪玩已完成部分', 'remaining_work': '另一席继续'}, fixture.admin)
            for user in (fixture.boss, outgoing_user, fixture.provider):
                post(f"{order_url}addons/payments/{payment.pk}/handovers/{ticket['id']}/decision/", {'accepted': True}, user)
            case = post('/api/admin/aftersales/open-negotiation/', {'order_id': order.pk,
                'affected_provider_account_ids': [closed.pk], 'reason': '仅终止另一席主单',
                'client_request_id': 'transfer-proof-case'}, fixture.admin)
            case_url = f"/api/admin/aftersales/{case['id']}/"
            income = order.providers.get(provider_account=closed).provider_income
            proposal = post(case_url + 'negotiation-proposal/', {'request_id': 'transfer-proof-proposal', 'expected_version': 0,
                'refund_units': 1000, 'provider_terms': [{'account_id': closed.pk, 'retained_units': income - 1000}],
                'explanation': '按原主单实退并保留一笔加购'}, fixture.admin)
            for user in (fixture.boss, fixture.provider):
                post(order_url + 'negotiation-proposal/', {'proposal_id': proposal['id'], 'accepted': True}, user)
            refund_url = case_url + 'negotiation-execution/'
            refund_body = {'proposal_id': proposal['id'], 'client_request_id': 'transfer-proof-refund'}
            original_refund = post(refund_url, refund_body, fixture.admin)

            segments = OrderParticipationSegment.objects.filter(attribution__order=order)
            first_segment = segments.get(provider_account=outgoing)
            closed_segment = segments.get(provider_account=closed)
            changes = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order)
            keys = IdempotencyKey.objects.filter(account=staff, scope=ordinary_transfer_receipt.SCOPE)
            seats = OrderTransferSeat.objects.filter(order=order)
            revisions = OrdinaryPostRefundTransferRevision.objects.filter(order=order)

            def original_money():
                ledger = Transaction.objects.filter(order=order) | Transaction.objects.filter(pk=payment.buyer_transaction_id)
                return (list(ledger.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin', 'balance_after')),
                    list(order.funding_allocations.order_by('pk').values_list('pk', 'amount', 'refunded_amount')),
                    list(order.refund_records.values_list('pk', 'amount', 'client_request_id')),
                    list(NegotiationExecutionShare.objects.filter(execution__refund__order=order).values_list(
                        'pk', 'assignment_id', 'original_income', 'burden', 'retained_income', 'income_transaction_id')))

            def state():
                return (original_money(), Transaction.objects.count(), list(keys.order_by('pk').values()),
                    list(seats.order_by('pk').values()), list(changes.order_by('pk').values()),
                    list(revisions.order_by('pk').values()), list(order.status_logs.order_by('pk').values()))

            def move(old, new, share, number=None):
                body = {'reason': '正常服务交接', 'transfers': [{'old_provider_id': old.pk, 'new_provider_id': new.pk,
                    'original_share': {'retained': share // 2, 'transferred': share // 2, 'agreement': '双方确认服务份额'}}]}
                if number is not None:
                    body['client_request_id'] = number
                return body

            original = original_money()
            url = f'/api/admin/orders/{order.pk}/transfer/'
            first_body = move(outgoing, incoming, first_segment.original_share, 'transfer-proof-first')
            barrier, visited = Barrier(2), local()
            real_replay = ordinary_transfer_receipt.replay_transfer
            token, _ = issue_account_tokens(staff)

            def await_first_lookup(locked_order, request):
                result = real_replay(locked_order, request)
                if not getattr(visited, 'first_lookup', False):
                    visited.first_lookup = True
                    self.assertIsNone(result)
                    barrier.wait(timeout=10)
                return result

            def send(_):
                try:
                    browser = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
                    return browser.post(url, first_body, format='json')
                finally:
                    connections.close_all()

            with patch.object(ordinary_transfer_receipt, 'replay_transfer', await_first_lookup):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first, duplicate = list(pool.map(send, range(2), timeout=30))
            fixture.ok(first)
            self.assertEqual((duplicate.status_code, duplicate.data), (200, first.data))
            self.assertEqual((keys.count(), changes.count(), revisions.count()), (1, 1, 1))
            second_segment = changes.get(previous_segment=first_segment).next_segment
            login(incoming_user)
            fixture.ok(client.post(order_url + 'participation-start/', {
                'segment_id': second_segment.pk, 'entry_image': flow.screenshot()}, format='multipart'))
            login(fixture.admin)
            second_body = move(incoming, outgoing, second_segment.original_share, 'transfer-proof-second')
            before = state()
            conflict = client.post(url, {**second_body, 'client_request_id': first_body['client_request_id']}, format='json')
            self.assertEqual((conflict.status_code, conflict.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
            self.assertEqual(state(), before)
            second = client.post(url, second_body, format='json')
            fixture.ok(second)
            self.assertEqual((keys.count(), changes.count(), revisions.count()), (2, 2, 2))
            self.assertEqual((seats.get(slot=first_segment.slot).transfer_count,
                              seats.get(slot=closed_segment.slot).transfer_count), (2, 0))
            self.assertEqual(original_money(), original)
            before = state()
            self.assertEqual(client.post(url, first_body, format='json').data, first.data)
            self.assertEqual(fixture.ok(client.get(refund_url, refund_body)), original_refund)
            self.assertEqual(post(refund_url, refund_body), original_refund)
            self.assertEqual(state(), before)

            original_key = keys.get(request_id=first_body['client_request_id'])
            bad = {**original_key.response, 'data': {**original_key.response['data'], 'ordinary_transfer_receipt': {
                **first.data['data']['ordinary_transfer_receipt'],
                'transfer_log_id': second.data['data']['ordinary_transfer_receipt']['transfer_log_id'],
            }}}
            keys.filter(pk=original_key.pk).update(response=bad)
            try:
                with self.subTest(damage='转单日志误指同经办同理由的第二次转单'):
                    corrupt = state()
                    replay = client.post(url, first_body, format='json')
                    self.assertEqual((replay.status_code, replay.data.get('errorCode')),
                                     (409, 'SERVICE_TRANSFER_RECEIPT_REVIEW'))
                    self.assertEqual(state(), corrupt)
            finally:
                keys.filter(pk=original_key.pk).update(response=original_key.response)

            credit = Transaction.objects.get(order=order, tx_type='REFUND')
            prepaid = order.funding_allocations.get(refunded_amount=1000)
            gift = order.funding_allocations.get(kind='GIFT')
            for corrections in (
                    [(Transaction.objects.filter(pk=credit.pk), 'coin_units_per_coin', 100, credit.coin_units_per_coin)],
                    [(order.funding_allocations.filter(pk=prepaid.pk), 'refunded_amount', 0, 1000)],
                    [(order.funding_allocations.filter(pk=prepaid.pk), 'refunded_amount', 0, 1000),
                     (order.funding_allocations.filter(pk=gift.pk), 'refunded_amount', 1000, 0)]):
                with self.subTest(damage=[(field, value) for _, field, value, _ in corrections]):
                    for rows, field, value, _ in corrections:
                        rows.update(**{field: value})
                    try:
                        corrupt = state()
                        status_read = client.get(refund_url, refund_body)
                        status_post = client.post(refund_url, refund_body, format='json')
                        self.assertEqual((status_read.status_code, status_post.status_code), (400, 400))
                        self.assertEqual(state(), corrupt)
                    finally:
                        for rows, field, _, value in corrections:
                            rows.update(**{field: value})
            self.assertEqual(state(), before)

            with store_context(stores[1]):
                other_boss = make_user()
                other = Order.objects.create(pk=order.pk, service=make_service(), customer=other_boss,
                    customer_account=get_or_create_account_for_legacy_user(other_boss), amount=1230,
                    original_amount=1230, status=Order.Status.PENDING, payment_status=Order.PaymentStatus.UNPAID)
            other_state = Order.objects.using('store_b').filter(pk=other.pk).values().get()
            other_ledger = Transaction.objects.using('store_b').count()
            self.assertEqual(client.post(url, first_body, format='json', HTTP_HOST='xa.esports.club').status_code, 401)
            self.assertEqual(Order.objects.using('store_b').filter(pk=other.pk).values().get(), other_state)
            self.assertEqual(Transaction.objects.using('store_b').count(), other_ledger)
            self.assertEqual(state(), before)

            with override_settings(SEGMENT_STANDARD_TRANSFER_ENABLED=True):
                legacy, _ = start_order('transfer-proof-existing-order')
                login(fixture.admin)
                ordinary = client.post(f'/api/admin/orders/{legacy.pk}/transfer/',
                    move(outgoing, incoming, first_segment.original_share), format='json')
                fixture.ok(ordinary)
                self.assertNotIn('ordinary_transfer_receipt', ordinary.data['data'])
                self.assertEqual(keys.count(), 2)

    def _exercise(self, fixture, finance):
        client, login = fixture.client, fixture.login

        def post(path, body, *, actor=None):
            if actor is not None:
                login(actor)
            return fixture.ok(client.post(path, body, format='json'))

        def reject_writes(execute, sql, params, many, context):
            self.assertNotIn(sql.lstrip().split(maxsplit=1)[0].upper(), ('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
            return execute(sql, params, many, context)

        boss = fixture.accounts[fixture.boss.pk]
        terminated = fixture.accounts[fixture.provider.pk]
        original_user = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        original = get_or_create_account_for_legacy_user(original_user)
        fixture.accounts[original_user.pk] = original
        profile = original_user.escort_profile
        profile.account, profile.deposit_business_cycle = original, original.business_cycle
        profile.level = make_escort_level(commission_rate=40)
        profile.save(update_fields=['account', 'deposit_business_cycle', 'level'])
        boss.inviter = get_or_create_account_for_legacy_user(make_user())
        boss.inviter_commission_rate = 30
        boss.save(update_fields=['inviter', 'inviter_commission_rate'])
        membership_role = fixture.admin.admin_membership.roles.first()
        membership_role.permissions = [*membership_role.permissions, 'support:edit']
        membership_role.save(update_fields=['permissions'])
        game = GameCategory.objects.create(name='隔离组合加购')
        fixture.service.game_category = game
        fixture.service.billing_provider_count = fixture.service.fulfillment_provider_count = 2
        fixture.service.commission_policy = 'FUN'
        fixture.service.save(update_fields=['game_category', 'billing_provider_count', 'fulfillment_provider_count', 'commission_policy'])
        for user in (fixture.provider, original_user):
            user.escort_profile.service_items.add(fixture.service)
            # 切换前必须已有旧钱包，不能依赖下单或协商顺便开户。
            Wallet.objects.get_or_create(user=user)
        addon = make_service(name='两笔原付款', game_category=game, is_addon=True)
        config = ServiceAddonConfiguration.objects.create(service=fixture.service, addon=addon, enabled=True,
            condition_mode='NONE', conditions='', version=1)
        ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=1000)
        fixture.ok(fixture.recharge())
        fixture.ok(fixture.recharge(trade_no='goal27-receipt-second', request_id='goal27-recharge-second'))
        order_id = post('/api/orders/create/', {'service_id': fixture.service.pk,
            'provider_ids': [terminated.pk, original.pk], 'gift_balance_amount': 1000,
            'support_contact_id': fixture.card.pk, 'client_request_id': 'goal27-main'}, actor=fixture.boss)['id']
        from orders.tests.factories import legacy_referral_order
        legacy_referral_order(order_id)
        order_url = f'/api/orders/orders/{order_id}/'
        for user in (fixture.provider, original_user):
            login(user)
            fixture.ok(client.post(order_url + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))

        login(fixture.boss)
        intents = order_url + 'addons/intents/'
        payment_ids = []
        for request_id in ('goal27-addon-return', 'goal27-addon-retained'):
            intent = post(intents, {'addon_id': addon.pk, 'unit': 'HOUR', 'quantity': 1,
                'configuration_version': 1, 'provider_account_id': original.pk, 'request_id': request_id,
                'expected_amount': 1000, 'gift_balance_amount': 0, 'compensation_balance_amount': 0})
            payment_ids.append(post(f"{intents}{intent['id']}/pay/", {})['payment_id'])
        paid = OrderAddonPayment.objects.filter(intent__order_id=order_id).order_by('pk')
        first_payment, sibling = (paid.get(pk=payment_id) for payment_id in payment_ids)
        original_segment = first_payment.intent.segment_id
        debit_rows = paid.values_list('pk', 'intent__request_id', 'intent__provider_id', 'intent__segment_id',
                                      'buyer_transaction_id', 'buyer_transaction__amount',
                                      'buyer_transaction__coin_units_per_coin')
        self.assertNotEqual(first_payment.buyer_transaction_id, sibling.buyer_transaction_id)
        debits = [(first_payment.pk, 'goal27-addon-return', original.pk, original_segment,
                   first_payment.buyer_transaction_id, -1000, 10),
                  (sibling.pk, 'goal27-addon-retained', original.pk, original_segment,
                   sibling.buyer_transaction_id, -1000, 10)]
        self.assertEqual(list(debit_rows.all()), debits)

        claim = fixture.ok(finance.post('shenglang', {**finance.data, 'request_id': str(uuid4()), 'amount': 1000}))['claim_id']
        fixture.ok(finance.action(claim, 'verify', {'request_id': str(uuid4())}, slug='shenglang'))
        allocation_url = f'/api/admin/platform/pass-refund-repayments/shenglang/{claim}/points-allocation'

        def fund_remaining_gap():
            remaining = verify_order_funding(order_id).remaining
            if remaining:
                fixture.ok(finance.client.post(allocation_url, {'request_id': str(uuid4()),
                    'order_id': order_id, 'amount': remaining}, format='json', HTTP_AUTHORIZATION='Bearer ' + finance.token))
            self.assertTrue(verify_order_funding(order_id).fully_funded)

        fund_remaining_gap()
        staff_tickets = f'/api/admin/orders/{order_id}/addons/payments/{first_payment.pk}/handovers/'
        user_tickets = order_url + f'addons/payments/{first_payment.pk}/handovers/'
        first = post(staff_tickets, {'request_id': 'original-addon-handover',
            'target_provider_account_id': terminated.pk, 'retained_basis_raw': 100,
            'completed_work': '原陪玩已完成部分', 'remaining_work': '另一席继续'}, actor=fixture.admin)
        first_vote = f"{user_tickets}{first['id']}/decision/"
        for user in (fixture.boss, original_user, fixture.provider):
            first_receipt = post(first_vote, {'accepted': True}, actor=user)
        self.assertEqual((first_receipt['id'], first_receipt['payment_id'], first_receipt['status'],
                          first_receipt['coin_units_per_coin']), (first['id'], first_payment.pk, 'ACCEPTED', 10))
        fund_remaining_gap()
        case = post('/api/admin/aftersales/open-negotiation/', {'order_id': order_id,
            'affected_provider_account_ids': [terminated.pk], 'reason': '仅终止另一席主单',
            'client_request_id': 'no-addon-case'}, actor=fixture.admin)
        case_path = f"/api/admin/aftersales/{case['id']}/"
        income = OrderProvider.objects.get(order_id=order_id, provider_account=terminated).provider_income
        terms = post(case_path + 'negotiation-proposal/', {'request_id': 'no-addon-proposal', 'expected_version': 0,
            'refund_units': 1000, 'provider_terms': [{'account_id': terminated.pk, 'retained_units': income - 1000}],
            'explanation': '按原主单实退并保留两笔加购'}, actor=fixture.admin)
        for user in (fixture.boss, fixture.provider):
            post(order_url + 'negotiation-proposal/', {'proposal_id': terms['id'], 'accepted': True}, actor=user)
        post(case_path + 'negotiation-execution/', {'proposal_id': terms['id'], 'client_request_id': 'no-addon-execute'},
             actor=fixture.admin)
        order = Order.objects.get(pk=order_id)
        self.assertEqual(order.refund_records.get().amount, 1000)
        self.assertFalse(order.addon_refunds.exists())

        returned = post(staff_tickets, {'request_id': 'zero-handover', 'target_provider_account_id': original.pk,
            'retained_basis_raw': 400, 'completed_work': '终止席已完成部分', 'remaining_work': '原陪玩继续完成'},
            actor=fixture.admin)
        last_ticket = OrderAddonHandover.objects.get(pk=returned['id'])
        self.assertEqual((last_ticket.previous_id, last_ticket.payment_id, last_ticket.target_segment_id),
                         (first['id'], first_payment.pk, original_segment))
        last_vote = f'{user_tickets}{last_ticket.pk}/decision/'
        for user in (fixture.boss, fixture.provider):
            post(last_vote, {'accepted': True}, actor=user)

        # A legacy provider wallet can still be linked only to its Django user.
        wallet_ids = []
        for user, account in ((fixture.provider, terminated), (original_user, original)):
            wallet = get_wallet(user=user, account=account, create=False, bind_missing=False)
            self.assertIsNotNone(wallet)
            self.assertEqual(wallet.coin_units_per_coin, 10)
            wallet_ids.append(wallet.pk)
        WalletBookWriteGate.objects.get_or_create(pk=1)
        store_connection = connections[order._state.db]
        pause = 'goal27-addon-return-cutover'
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True):
            self.assertTrue(pause_wallet_writes(pause))
            login(original_user)
            denied = client.post(last_vote, {'accepted': True}, format='json')
            self.assertEqual((denied.status_code, denied.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), denied.data)
            last_ticket.refresh_from_db()
            self.assertEqual((last_ticket.status, last_ticket.accepted_at), ('PENDING', None))
            self.assertFalse(OrderAddonFundingReleaseRun.objects.filter(handover=last_ticket).exists())
            with store_connection.execute_wrapper(reject_writes):
                self.assertEqual(post(first_vote, {'accepted': True}), first_receipt)
            self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
            with store_connection.execute_wrapper(reject_writes):
                self.assertEqual(post(first_vote, {'accepted': True}), first_receipt)
            self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
            last_receipt = post(last_vote, {'accepted': True}, actor=original_user)
            self.assertEqual((last_receipt['id'], last_receipt['status'], last_receipt['coin_units_per_coin']),
                             (last_ticket.pk, 'ACCEPTED', 10))

            def assert_own_receipt(receipt, units):
                self.assertEqual((receipt['id'], receipt['payment_id'], receipt['coin_units_per_coin']),
                                 (last_ticket.pk, first_payment.pk, units))
                self.assertEqual([(row['account_id'], row['role'], row['accepted']) for row in receipt['decisions']],
                                 [(original.pk, 'PROVIDER', True)])
                scale = units // 10
                self.assertEqual([(row['segment_id'], row['provider_account_id'], row['basis_raw'], row['is_current'])
                                  for row in receipt['shares']],
                                 [(original_segment, original.pk, 100 * scale, False),
                                  (original_segment, original.pk, 500 * scale, True)])

            with self.subTest(receipt='approval'):
                assert_own_receipt(last_receipt, 10)
            ledger_before = list(order.transactions.order_by('pk').values())
            with store_connection.execute_wrapper(reject_writes):
                receipts = fixture.ok(client.get(user_tickets))
                self.assertEqual([row['id'] for row in receipts], [last_ticket.pk, first['id']])
                with self.subTest(receipt='list'):
                    assert_own_receipt(receipts[0], 100)
                self.assertEqual(post(last_vote, {'accepted': True}), last_receipt)
                sibling_tickets = order_url + f'addons/payments/{sibling.pk}/handovers/'
                self.assertEqual(fixture.ok(client.get(sibling_tickets)), [])
                denied = client.post(f'{sibling_tickets}{last_ticket.pk}/decision/', {'accepted': True}, format='json')
                self.assertEqual(denied.status_code, 404, denied.data)

            current_share = last_ticket.shares.filter(is_current=True)
            current_share.update(segment_id=last_ticket.source_segment_id)
            try:
                with store_connection.execute_wrapper(reject_writes), self.subTest(receipt='wrong-segment'):
                    responses = [client.get(user_tickets), client.post(last_vote, {'accepted': True}, format='json')]
                    self.assertEqual([response.status_code for response in responses], [400, 400])
            finally:
                current_share.update(segment_id=original_segment)

            for actor, tickets in ((fixture.boss, user_tickets), (fixture.admin, staff_tickets)):
                login(actor)
                receipt = fixture.ok(client.get(tickets))[0]
                self.assertEqual((receipt['id'], len(receipt['decisions'])), (last_ticket.pk, 3))
            login(original_user)

            order.refresh_from_db()
            main_refund = order.refund_records.get()
            self.assertEqual((order.payment_status, main_refund.amount), (Order.PaymentStatus.PARTIALLY_REFUNDED, 1000))
            main_refund_rows = order.refund_records.filter(pk=main_refund.pk)
            main_refund_rows.update(amount=0)
            try:
                with store_connection.execute_wrapper(reject_writes), self.subTest(receipt='zeroed-main-refund'):
                    responses = [client.get(user_tickets), client.post(last_vote, {'accepted': True}, format='json')]
                    self.assertEqual([response.status_code for response in responses], [400, 400])
                    for response in responses:
                        self.assertIn('核对', str(response.data))
            finally:
                main_refund_rows.update(amount=main_refund.amount)
            with store_connection.execute_wrapper(reject_writes):
                assert_own_receipt(fixture.ok(client.get(user_tickets))[0], 100)
                self.assertEqual(post(last_vote, {'accepted': True}), last_receipt)

            cycle = original.business_cycle
            type(original).objects.filter(pk=original.pk).update(business_cycle=cycle + 1)
            try:
                original.refresh_from_db()
                login(original_user)
                self.assertEqual(fixture.ok(client.get(user_tickets)), [])
                denied = client.post(last_vote, {'accepted': True}, format='json')
                self.assertEqual(denied.status_code, 400, denied.data)
            finally:
                type(original).objects.filter(pk=original.pk).update(business_cycle=cycle)
                original.refresh_from_db()
                login(original_user)
            with store_connection.execute_wrapper(reject_writes):
                self.assertEqual(post(last_vote, {'accepted': True}), last_receipt)
            self.assertEqual(list(order.transactions.order_by('pk').values()), ledger_before)
            self.assertEqual(list(debit_rows.all()), debits)

            fixture.ok(client.post(order_url + 'complete/', {'completion_image': flow.screenshot()}, format='multipart'))
            submitted_at = []
            for user, account in ((fixture.provider, terminated), (original_user, original)):
                report = ProviderReport.objects.get(order_id=order_id, provider_account=account)
                report_url = f'/api/wallet/reports/{report.pk}/'
                login(user)
                kinds = ('COMPLETION', 'RESULT') if account.pk == terminated.pk else ('RESULT',)
                for kind in kinds:
                    fixture.ok(client.post(report_url + 'images/', {'kind': kind, 'image': flow.screenshot()}, format='multipart'))
                post(report_url + 'submit/', {})
                post(f'/api/admin/reports/{report.pk}/approve/', {}, actor=fixture.admin)
                report.refresh_from_db()
                submitted_at.append(report.submitted_at)

            wallets = Wallet.objects.filter(pk__in=wallet_ids).order_by('pk')
            self.assertEqual(list(wallets.values_list('coin_units_per_coin', flat=True)), [100, 100])
            balances = wallets.values_list('pk', 'balance', 'frozen_amount', 'coin_units_per_coin')
            credits = OrderAddonSettlement.objects.filter(payment__in=paid).order_by('pk').values_list(
                'pk', 'payment_id', 'segment_id', 'income_transaction__wallet__account_id', 'amount',
                'income_transaction_id', 'income_transaction__amount', 'income_transaction__coin_units_per_coin')
            self.assertFalse(credits.exists())
            ledger = order.transactions.order_by('pk').values_list('pk', 'wallet_id', 'tx_type', 'amount', 'coin_units_per_coin')
            with flow.settlement_time(max(submitted_at) + timedelta(hours=77)):
                self.assertTrue(process_order(order_id))
                posted = list(credits.all())
                entries = list(ledger.all())
                paid_balances = list(balances.all())
                order.refresh_from_db()
                settled_at = order.settled_at
                process_order(order_id)
            order.refresh_from_db()
            self.assertIsNotNone(settled_at)
            self.assertEqual(order.settled_at, settled_at)
            self.assertEqual(order.points_settlement.ordinary_refund_addon_evidence.wallet_cutover_id, pause)
            self.assertCountEqual([(payment_id, segment, account, amount, raw, unit)
                                  for _, payment_id, segment, account, amount, _, raw, unit in posted], [
                (first_payment.pk, last_ticket.source_segment_id, terminated.pk, 320, 3200, 100),
                (first_payment.pk, original_segment, original.pk, 360, 3600, 100),
                (sibling.pk, original_segment, original.pk, 600, 6000, 100),
            ])
            addon_remark = f'订单收入：{order.order_no} 加购 '
            self.assertCountEqual(order.transactions.filter(tx_type='INCOME', remark__startswith=addon_remark)
                                  .values_list('pk', 'remark'),
                                  [(tx_id, f'{addon_remark}{payment_id}') for _, payment_id, _, _, _, tx_id, *_ in posted])
            self.assertEqual(list(credits.all()), posted)
            self.assertEqual(list(ledger.all()), entries)
            self.assertEqual(list(balances.all()), paid_balances)
            self.assertEqual(list(debit_rows.all()), debits)
