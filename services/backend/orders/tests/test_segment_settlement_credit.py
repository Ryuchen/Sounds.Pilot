from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APITransactionTestCase
from common import integration_gates
from stores.db import connection, transaction

from orders.models import AfterSale, OrderSegmentPersonSettlement, OrderSegmentReportSubmission, OrderSegmentSettlementManifest
from orders.segment_settlement import settle_due_segment_people
from orders.settlement import SettlementError
from orders.tests import test_segment_settlement_plan as fixture
from wallet.models import Transaction
from wallet.services import get_wallet


@override_settings(ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   SEGMENT_REPORT_ENABLED=True, SEGMENT_SETTLEMENT_ENABLED=True,
                   SEGMENT_STANDARD_TRANSFER_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                   PRESTART_HANDOFF_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False,
                   CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class SegmentSettlementCreditTest(APITransactionTestCase):
    setUp = fixture.SegmentSettlementPlanTest.setUp
    login = fixture.SegmentSettlementPlanTest.login
    ok = fixture.SegmentSettlementPlanTest.ok
    recharge = fixture.SegmentSettlementPlanTest.recharge
    new_order = fixture.SegmentSettlementPlanTest.new_order
    replacement = fixture.SegmentSettlementPlanTest.replacement
    transfer = fixture.SegmentSettlementPlanTest.transfer
    prepare = fixture.SegmentSettlementPlanTest.prepare
    act = fixture.SegmentSettlementPlanTest.act
    review = fixture.SegmentSettlementPlanTest.review
    finished_order = fixture.SegmentSettlementPlanTest.finished_order
    submit_and_approve = fixture.SegmentSettlementPlanTest.submit_and_approve

    def test_settlement_identifiers_survive_inner_rollback_without_orphans(self):
        from identifiers.models import EntityNumber
        from identifiers.services import batch_entity_numbers, entity_key, get_entity_number
        from orders.models import GameCategory

        with transaction.atomic(), batch_entity_numbers(transaction.get_connection()):
            kept = GameCategory.objects.create(name='保留')
            with transaction.atomic():
                lost = GameCategory.objects.create(name='撤销')
                self.assertTrue(get_entity_number(kept))
                transaction.set_rollback(True)
        label, pk = entity_key(kept)
        number = EntityNumber.objects.get(entity_type=label, entity_id=pk)
        self.assertEqual(get_entity_number(kept), number.code)
        self.assertFalse(EntityNumber.objects.filter(entity_type=label, entity_id=str(lost.pk)).exists())

    def mature(self, order):
        """Advance the trusted observation without rewriting attested reports."""
        order.refresh_from_db()
        now = timezone.now()
        submissions = list(OrderSegmentReportSubmission.objects.filter(
            report__segment__attribution__order=order, status='APPROVED'))
        deadlines = [order.completed_at + timedelta(hours=order.service_aftersale_hours)]
        deadlines.extend(row.submitted_at + timedelta(hours=order.service_freeze_hours)
                         for row in submissions)
        observed = max(deadlines) + timedelta(hours=1)
        previous = getattr(self, 'settlement_time', None)
        self.settlement_time = max(previous, observed) if previous else observed

    def settle(self, order):
        from orders.models import Order
        observed = getattr(self, 'settlement_time', None) or timezone.now()
        from orders.tests.test_release_flow import settlement_time
        with settlement_time(observed), transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            return settle_due_segment_people(locked)

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_native_principal_transfer_credits_each_frozen_rate_in_hundredths(self):
        self.exercise_native_principal_transfer()

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_native_service_transfer_posts_penalty_and_keeps_service_shares(self):
        self.exercise_native_principal_transfer(with_penalty=True)

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
                       ORDINARY_SERVICE_FUNDING_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
                       PLATFORM_PASS_REPAYMENT_ENABLED=True, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False)
    def test_native_selected_principal_transfer_preserves_funding_and_membership(self):
        self.exercise_native_principal_transfer(selected=True)

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_native_fixed_transfer_uses_changed_entry_rule(self):
        self.exercise_native_principal_transfer(fixed_case='changed')

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_native_fixed_transfer_preserves_same_rule_fee(self):
        self.exercise_native_principal_transfer(fixed_case='same')

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_native_fixed_transfer_treats_same_amount_from_another_source_as_new_rule(self):
        self.exercise_native_principal_transfer(fixed_case='new_source')

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_native_transfer_keeps_fixed_and_percentage_entry_terms(self):
        self.exercise_native_principal_transfer(fixed_case='fixed_to_percent')

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_native_transfer_keeps_percentage_and_fixed_entry_terms(self):
        self.exercise_native_principal_transfer(fixed_case='percent_to_fixed')

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_native_fixed_transfer_caps_incoming_fee_at_original_share(self):
        self.exercise_native_principal_transfer(fixed_case='capped')

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                       ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_native_fixed_transfer_freezes_incoming_promotion(self):
        self.exercise_native_principal_transfer(fixed_case='promotion')

    def exercise_native_principal_transfer(self, *, converted_store=False, selected=False, defer_benefits=False,
                                           fixed_case=None, with_penalty=False):
        from common.mysql_test_support import mysql_settlement_time
        from console.roi_period import period_revenue
        from console.segmented_roi import costs
        from django.db import DatabaseError
        from django.db.models import F
        from engagement.models import (ConsumptionConfirmation, LicenseConsumptionPointsDecision, LicenseRefundVipDecision,
                                       OrderFundingAllocation, PointFundingLot, PointLedger, RechargePackage)
        from engagement.services import config
        from rest_framework.exceptions import ValidationError
        from engagement.tasks import confirm_due_consumption
        from orders.commission import FIXED_KEY, TYPE_KEY
        from orders.models import (Order, OrderOriginalShareTransfer, OrderParticipationSegment,
                                   OrderSegmentFinancialSnapshot, OrderSegmentTransferBasis, OrderTransferSeatEvent)
        from orders.tests.test_release_flow import screenshot
        from wallet.models import DisposeRecord, IdempotencyKey, SystemConfig, Wallet, WALLET_COIN_UNITS_KEY, get_platform_wallet

        replacement = self.replacement()
        wallets = [get_platform_wallet()]
        for provider in (self.provider, replacement):
            profile = provider.escort_profile
            profile.deposit_mode = 'CASH'
            profile.deposit_paid = profile.effective_deposit_required
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            wallets.append(get_wallet(account=self.accounts[provider.pk], user=provider))
        price = 9000 if fixed_case else 150
        old_base, new_base = price // 3, price - price // 3
        old_income, new_income, store_income = {
            None: (465, 870, 165), 'same': (23340, 46660, 20000), 'changed': (23340, 46460, 20200),
            'new_source': (23340, 46660, 20000), 'fixed_to_percent': (23340, 52200, 14460),
            'percent_to_fixed': (27900, 46460, 15640), 'capped': (23340, 0, 66660),
            'promotion': (23340, 46460, 20200),
        }[fixed_case]
        original_fixed = fixed_case and fixed_case != 'percent_to_fixed'
        original_income = 70000 if original_fixed else (83700 if fixed_case else 1395)
        self.service.price, self.service.commission_rate = price, 7
        if original_fixed:
            self.service.commission_override = True
            self.service.commission_type = 'FIXED'
            self.service.commission_fixed = 2000
        self.service.save(update_fields=['price', 'commission_rate', 'commission_override',
                                         'commission_type', 'commission_fixed', 'updated_at'])
        if selected:
            self.login(self.admin)
            for amount in (old_base, price):
                RechargePackage.objects.create(amount=amount, gift_amount=0, active=True)
                self.ok(self.client.post('/api/admin/wallets/recharge/', {
                    'account_id': self.accounts[self.boss.pk].pk, 'amount': amount, 'gift_amount': 0,
                    'trade_no': f'transfer-recharge-{amount}', 'client_request_id': f'transfer-recharge-{amount}',
                    'proof_image': screenshot(),
                }, format='multipart'))
        else:
            self.ok(self.recharge())
        if converted_store:
            from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

            key = 'native-service-transfer-wallet-conversion'
            self.assertTrue(pause_wallet_writes(key))
            self.assertTrue(convert_live_wallets(pause_request_id=key)['changed'])
            self.assertTrue(resume_wallet_writes(key, expected_coin_units=100))
        else:
            Wallet.objects.filter(pk__in=[wallet.pk for wallet in wallets]).update(coin_units_per_coin=100)
            Wallet.objects.filter(account=self.accounts[self.boss.pk]).update(
                coin_units_per_coin=100, balance=F('balance') * 10, total_recharge=F('total_recharge') * 10,
                total_gift=F('total_gift') * 10,
            )
            if selected:
                PointFundingLot.objects.filter(account=self.accounts[self.boss.pk]).update(
                    coin_units_per_coin=100, remaining=F('remaining') * 10, gift_remaining=F('gift_remaining') * 10,
                )
            SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        if selected:
            operation = config()
            operation.vip_enabled, operation.points_enabled, operation.base_points_rate = True, True, 100
            operation.save(update_fields=['vip_enabled', 'points_enabled', 'base_points_rate'])
        self.login(self.boss)
        purchase = {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'native-transfer-purchase',
        }
        if selected:
            purchase.update(gift_balance_amount=0, compensation_balance_amount=0)
        if selected or fixed_case:
            purchase['coin_units_per_coin'] = 100
            quote = self.ok(self.client.post('/api/orders/quote/', purchase, format='json'))
            self.assertEqual((quote['amount'], quote['coin_units_per_coin']), (price * 10, 100))
            purchase['expected_amount'] = quote['amount']
        bought = self.ok(self.client.post('/api/orders/create/', purchase, format='json'))
        order = Order.objects.get(pk=bought['id'])
        funding_terms = order.funding_terms
        if selected:
            self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('kind', 'amount', 'refunded_amount')),
                             [('PREPAID', old_base * 10, 0), ('PREPAID', new_base * 10, 0)])
        original = order.precise_settlement.shares.get()
        payment = order.precise_settlement.payment
        self.assertEqual((payment.amount, payment.coin_units_per_coin, original.provider_income),
                         (-price * 10, 100, original_income))
        path = f'/api/orders/orders/{order.pk}/'
        self.login(self.provider)
        self.ok(self.client.post(f'{path}start/', {'entry_image': screenshot()}, format='multipart'))
        if fixed_case in ('changed', 'percent_to_fixed', 'capped'):
            self.service.commission_override = True
            self.service.commission_type = 'FIXED'
            self.service.commission_fixed = 10000 if fixed_case == 'capped' else 2030
            self.service.save(update_fields=['commission_override', 'commission_type', 'commission_fixed', 'updated_at'])
        elif fixed_case == 'promotion':
            from promotions.models import Promotion

            now = timezone.now()
            promotion = Promotion.objects.create(title='接替抽成', commission_type='FIXED', commission_fixed=2030,
                is_active=True, start_at=now - timedelta(days=1), end_at=now + timedelta(days=1))
        elif fixed_case == 'new_source':
            self.service.commission_override = False
            self.service.save(update_fields=['commission_override', 'updated_at'])
            SystemConfig.objects.update_or_create(key=TYPE_KEY, defaults={'value': 'FIXED'})
            SystemConfig.objects.update_or_create(key=FIXED_KEY, defaults={'value': '2000'})
        elif not fixed_case or fixed_case == 'fixed_to_percent':
            self.service.commission_type = 'PERCENT'
            self.service.commission_rate = 13
            self.service.save(update_fields=['commission_type', 'commission_rate', 'updated_at'])
        self.login(self.admin)
        transfer_path = f'/api/admin/orders/{order.pk}/transfer/'
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertIs(detail['native_wallet_transfer'], True)
        penalty = 109 if with_penalty else 0
        payload = {'reason': '客服协调更换', 'client_request_id': 'native-transfer-confirmed',
                   'penalty_coin_units_per_coin': 100, 'transfers': [{
                       'old_provider_id': self.accounts[self.provider.pk].pk,
                       'new_provider_id': self.accounts[replacement.pk].pk,
                       'split_type': 'PERCENT', 'split_value': 0, 'penalty_amount': penalty,
                       'reason': '本' * 254 + ' 次服务转单罚款' if with_penalty else '',
                       'original_share': {'retained': old_base, 'transferred': new_base, 'agreement': '双方确认原价份额'},
                   }]}
        if with_penalty:
            payload['native_wallet_transfer'] = True
            outgoing_profile = self.provider.escort_profile
            deposit_before = outgoing_profile.deposit_paid
            role = self.admin.admin_membership.roles.get()
            role.permissions = [*role.permissions, 'escort:view', 'escort:dispose']
            role.save(update_fields=['permissions'])
            self.ok(self.client.post(f'/api/admin/escorts/{outgoing_profile.pk}/dispose/', {
                'dispose_type': 'REWARD', 'coin_units_per_coin': 100, 'amount': 209, 'reason': '隔离测试奖励',
                'client_request_id': 'native-penalty-initial-wallet-funds',
            }, format='json'))
            stale = self.client.post(transfer_path, {**payload, 'penalty_coin_units_per_coin': 10}, format='json')
            self.assertEqual((stale.status_code, stale.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'))
            move = payload['transfers'][0]
            insufficient = self.client.post(transfer_path, {**payload, 'transfers': [{**move, 'penalty_amount': 210}]},
                                            format='json')
            self.assertEqual(insufficient.data['code'], 400)
            self.assertFalse(OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())
            self.assertFalse(OrderTransferSeatEvent.objects.filter(seat__order=order).exists())
            self.assertFalse(order.transactions.filter(tx_type='PENALTY').exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=payload['client_request_id']).exists())
            self.assertEqual(Wallet.objects.get(account_id=outgoing_profile.account_id).balance, 209)
            incoming_profile = replacement.escort_profile
            with transaction.atomic():
                type(incoming_profile).objects.filter(pk=incoming_profile.pk).update(status=incoming_profile.Status.OFFLINE)
                offline = self.client.post(transfer_path, payload, format='json')
                self.assertEqual(offline.data['errorCode'], 'TRANSFER_PENALTY_REFUSED')
                self.assertFalse(IdempotencyKey.objects.filter(request_id=payload['client_request_id']).exists())
                transaction.set_rollback(True)
        with transaction.atomic():
            Wallet.objects.filter(account=self.accounts[self.provider.pk]).update(coin_units_per_coin=10)
            response = self.client.post(transfer_path, payload, format='json')
            self.assertEqual(response.data['code'], 400)
            self.assertEqual(OrderParticipationSegment.objects.filter(attribution__order=order).count(), 1)
            transaction.set_rollback(True)
        if fixed_case == 'promotion':
            from orders.segment_native_wallet import prepare as prepare_transfer

            with ExitStack() as transfer_attempt:
                def finish_after_promotion_expires(*args, **kwargs):
                    terms = prepare_transfer(*args, **kwargs)
                    transfer_attempt.enter_context(patch('django.utils.timezone.now',
                        return_value=promotion.end_at + timedelta(seconds=1)))
                    return terms

                transfer_attempt.enter_context(patch('console.views_orders.prepare',
                                                     side_effect=finish_after_promotion_expires))
                response = self.client.post(transfer_path, payload, format='json')
                self.assertEqual((response.data['code'], response.data['msg']),
                                 (400, '百分位转单的原价与抽成凭证待核对'))
                self.assertEqual(OrderParticipationSegment.objects.filter(attribution__order=order).count(), 1)
        if with_penalty and converted_store:
            from concurrent.futures import ThreadPoolExecutor
            from threading import Barrier

            from django.db import connections
            from rest_framework.test import APIClient

            from club_accounts.tokens import issue_account_tokens
            from stores.context import current_store, store_context

            store = current_store()
            host = self.client.defaults['HTTP_HOST']
            token, _ = issue_account_tokens(self.accounts[self.admin.pk])
            ready = Barrier(2, timeout=10)

            def submit():
                try:
                    with store_context(store):
                        client = APIClient(HTTP_HOST=host)
                        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                        ready.wait()
                        return client.post(transfer_path, payload, format='json')
                finally:
                    for conn in connections.all(initialized_only=True):
                        conn.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = [pool.submit(submit), pool.submit(submit)]
                result, concurrent = [self.ok(reply.result(timeout=25)) for reply in replies]
            self.assertEqual(result, concurrent)
        else:
            result = self.ok(self.client.post(transfer_path, payload, format='json'))
        receipt = result['native_transfer_receipt']
        if with_penalty:
            debit = order.transactions.get(tx_type='PENALTY')
            record = DisposeRecord.objects.get(transaction=debit)
            proof = result['transfer_penalty_receipt']
            event = OrderOriginalShareTransfer.objects.get(pk=receipt['event_id'])
            seat_event = OrderTransferSeatEvent.objects.get(seat__order=order)
            line = {'seat_event_id': seat_event.pk, 'dispose_id': record.pk, 'transaction_id': debit.pk,
                    'account_id': self.accounts[self.provider.pk].pk, 'new_account_id': self.accounts[replacement.pk].pk,
                    'amount': penalty}
            self.assertEqual(proof['penalties'], [line])
            stored_reason = move['reason'].strip()[:255]
            self.assertEqual(event.native_wallet_proof['transfer']['penalty'], {'line': line, 'reason': stored_reason})
            self.assertEqual((debit.amount, debit.coin_units_per_coin, debit.balance_before, debit.balance_after),
                             (-109, 100, 209, 100))
            self.assertEqual((proof['transfer_log_id'], proof['operator_cycle']),
                             (receipt['transfer_log_id'], receipt['operator_cycle']))
            outgoing_profile.refresh_from_db()
            self.assertEqual((record.reason, outgoing_profile.total_penalty, outgoing_profile.total_penalty_tail_hundredths,
                              outgoing_profile.deposit_paid),
                             (stored_reason, 10, 9, deposit_before))
            self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            original_key = IdempotencyKey.objects.get(request_id=payload['client_request_id'])
            self.assertEqual(original_key.scope, 'admin.transfer.native')
            with transaction.atomic():
                IdempotencyKey.objects.filter(pk=original_key.pk).update(scope='admin.transfer.penalty')
                wrong_scope = self.client.post(transfer_path, payload, format='json')
                self.assertEqual((wrong_scope.status_code, wrong_scope.data['errorCode']), (409, 'TRANSFER_PENALTY_RECEIPT_REVIEW'))
                transaction.set_rollback(True)
            with transaction.atomic():
                DisposeRecord.objects.filter(pk=record.pk).update(reason='与原罚单不符')
                damaged = self.client.post(transfer_path, payload, format='json')
                self.assertEqual((damaged.status_code, damaged.data['errorCode']), (409, 'SERVICE_TRANSFER_RECEIPT_REVIEW'))
                transaction.set_rollback(True)
            with transaction.atomic():
                DisposeRecord.objects.create(transaction=debit, account_id=record.account_id, user_id=record.user_id,
                    dispose_type=record.dispose_type, amount=record.amount, coin_units_per_coin=record.coin_units_per_coin,
                    reason=record.reason, operator_id=record.operator_id, operator_account_id=record.operator_account_id)
                duplicate = self.client.post(transfer_path, payload, format='json')
                self.assertEqual((duplicate.status_code, duplicate.data['errorCode']), (409, 'SERVICE_TRANSFER_RECEIPT_REVIEW'))
                transaction.set_rollback(True)
            if converted_store:
                key = 'native-service-transfer-receipt-during-pause'
                self.assertTrue(pause_wallet_writes(key))
                try:
                    self.assertEqual(self.ok(self.client.post(transfer_path, payload, format='json')), result)
                finally:
                    self.assertTrue(resume_wallet_writes(key, expected_coin_units=100))
            else:
                self.assertEqual(self.ok(self.client.post(transfer_path, payload, format='json')), result)
            self.login(self.provider)
            overview = self.ok(self.client.get('/api/wallet/provider-benefits/'))
            self.assertEqual([(row['signed_amount'], row['coin_units_per_coin']) for row in overview['dispose_records']
                              if row['id'] == record.pk], [(-109, 100)])
            self.login(self.admin)
        if fixed_case:
            event = OrderOriginalShareTransfer.objects.get(pk=receipt['event_id'])
            proof = event.native_wallet_proof
            fixed = proof['transfer']['fixed_commission']
            self.assertIs(fixed['same_rule'], fixed_case == 'same')
            self.assertEqual(proof['funding'].get('fixed_rule'), original.fixed_rule)
            if fixed_case == 'new_source':
                self.assertEqual((proof['funding']['fixed_rule']['source'], fixed['incoming_rule']['source']),
                                 ('service', 'global'))
                self.assertEqual(fixed['incoming_rule']['configured_amount'], original.fixed_rule['configured_amount'])
                SystemConfig.objects.update_or_create(key=FIXED_KEY, defaults={'value': '2500'})
            elif fixed_case == 'promotion':
                self.assertEqual((fixed['incoming_rule']['source'], fixed['incoming_rule']['record_id']),
                                 ('promotion', promotion.pk))
                promotion.is_active = False
                promotion.save(update_fields=['is_active', 'updated_at'])
            if fixed['incoming_rule']:
                with transaction.atomic():
                    OrderSegmentFinancialSnapshot.objects.filter(segment=event.next_segment).update(
                        entry_fixed_rule={**fixed['incoming_rule'], 'record_id': fixed['incoming_rule']['record_id'] + 1})
                    self.assertEqual(self.client.post(transfer_path, payload, format='json').status_code, 409)
                    transaction.set_rollback(True)
        self.assertEqual(self.ok(self.client.post(transfer_path, payload, format='json'))['native_transfer_receipt'], receipt)
        self.assertEqual(self.client.post(transfer_path, {**payload, 'reason': '修改原指令'}, format='json').status_code, 409)
        if selected:
            with transaction.atomic():
                lot_id = order.funding_allocations.order_by('pk').first().lot_id
                PointFundingLot.objects.filter(pk=lot_id).update(coin_units_per_coin=10)
                self.assertEqual(self.client.post(transfer_path, payload, format='json').status_code, 409)
                transaction.set_rollback(True)
        with transaction.atomic():
            OrderSegmentTransferBasis.objects.filter(transfer_id=receipt['event_id']).update(remainder_numerator=1)
            self.assertEqual(self.client.post(transfer_path, payload, format='json').status_code, 409)
            transaction.set_rollback(True)
        old, new = OrderParticipationSegment.objects.filter(attribution__order=order).order_by('pk')
        self.service.commission_rate, self.service.commission_fixed = 20, 2500
        self.service.save(update_fields=['commission_rate', 'commission_fixed', 'updated_at'])
        self.login(self.provider)
        self.ok(self.client.post(f'{path}participation-evidence/', {
            'segment_id': old.pk, 'completion_image': screenshot(),
        }, format='multipart'))
        self.login(replacement)
        self.ok(self.client.post(f'{path}participation-start/', {
            'segment_id': new.pk, 'entry_image': screenshot(),
        }, format='multipart'))
        self.ok(self.client.post(f'{path}complete/', {'completion_image': screenshot()}, format='multipart'))
        if selected:
            self.login(self.admin)
            preview_url = f'/api/admin/orders/{order.pk}/segment-refund-preview/'
            scope = {'refund_amount': 1000, 'coin_units_per_coin': 100,
                     'affected_provider_account_ids': [self.accounts[replacement.pk].pk]}
            with override_settings(SEGMENT_REFUND_PREVIEW_ENABLED=True):
                preview = self.ok(self.client.post(preview_url, scope, format='json'))
                self.assertEqual((preview['coin_units_per_coin'], preview['refund_amount'], preview['original_amount']),
                                 (100, 1000, price * 10))
                self.assertEqual(preview['payment_sources'], [{'kind': 'PREPAID', 'amount': 1000}])
                row = preview['burdens'][0]
                self.assertEqual((row['pending_income'], row['deposit_amount'], row['shortfall']), (new_income, 130, 0))
                with transaction.atomic():
                    Transaction.objects.filter(pk=payment.pk).update(coin_units_per_coin=10)
                    self.assertEqual(self.client.post(preview_url, scope, format='json').status_code, 409)
                    transaction.set_rollback(True)
                self.assertFalse(order.refund_records.exists())
        self.submit_and_approve(order, old, self.provider)
        if fixed_case:
            self.login(self.admin)
            plan = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/segment-settlement-plan/'))
            self.assertEqual((plan['coin_units_per_coin'], plan['store_income']), (100, store_income))
            self.assertEqual([(item['fee'], item['income']) for item in plan['segments']],
                             [(old_base * 10 - old_income, old_income), (new_base * 10 - new_income, new_income)])
        self.mature(order)
        def observed():
            if connection.vendor == 'mysql':
                return mysql_settlement_time(self.settlement_time)
            return patch('django.utils.timezone.now', return_value=self.settlement_time)

        with observed(), transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            if with_penalty:
                with transaction.atomic():
                    Transaction.objects.filter(pk=debit.pk).update(balance_after=101)
                    with self.assertRaises(SettlementError):
                        settle_due_segment_people(locked)
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                    transaction.set_rollback(True)
            self.assertEqual(settle_due_segment_people(locked), [self.provider.pk])
            self.assertEqual(settle_due_segment_people(locked), [])
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        self.submit_and_approve(order, new, replacement)
        self.mature(order)
        with observed():
            if selected or fixed_case:
                with transaction.atomic():
                    profile = replacement.escort_profile
                    profile.deposit_mode = 'EARNINGS'
                    profile.save(update_fields=['deposit_mode'])
                    with self.assertLogs('engagement.tasks', 'ERROR'):
                        self.assertEqual(confirm_due_consumption(), 0)
                    self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 1)
                    transaction.set_rollback(True)
            with transaction.atomic():
                Transaction.objects.create(wallet=get_platform_wallet(), order=order, tx_type='DEPOSIT_INCOME',
                    amount=1, coin_units_per_coin=100, balance_before=0, balance_after=1)
                with self.assertLogs('engagement.tasks', 'ERROR'):
                    self.assertEqual(confirm_due_consumption(), 0)
                self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 1)
                transaction.set_rollback(True)
            with ExitStack() as checks:
                if defer_benefits:
                    checks.enter_context(override_settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True,
                                                           LICENSE_SNAPSHOT_CACHE_ENABLED=False))
                    checks.enter_context(patch('stores.license_snapshot.business_status',
                                               side_effect=DatabaseError('isolated control-plane outage')))
                self.assertEqual(confirm_due_consumption(), 0 if defer_benefits else 1)
            self.assertEqual(confirm_due_consumption(), 0)
        entries = [('PAY', -price * 10, 100)]
        if with_penalty:
            entries.append(('PENALTY', -109, 100))
            self.assertEqual(Wallet.objects.get(account_id=outgoing_profile.account_id).balance, 100 + old_income)
        entries.append(('INCOME', old_income, 100))
        if new_income:
            entries.append(('INCOME', new_income, 100))
        entries.append(('SHOP_INCOME', store_income, 100))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')), entries)
        if not any((fixed_case, converted_store, selected, defer_benefits, with_penalty)):
            from orders.reconciliation import reconcile_order
            from stores.context import resolve_store, store_context

            store = resolve_store()
            with store_context(store):
                evidence = reconcile_order(store.slug, order_id=order.pk)
            self.assertEqual(evidence['ledger']['differences'], [])
            self.assertEqual([s['due'] for s in evidence['segments']], [old_income, new_income])
            self.assertEqual([p['actual'] for p in evidence['settlement']['people']], [old_income, new_income])
        if not new_income:
            settled = OrderSegmentPersonSettlement.objects.get(manifest__order=order,
                                                               account=self.accounts[replacement.pk])
            self.assertEqual((settled.amount, settled.income_transaction_id), (0, None))
        if fixed_case:
            from wallet.models import PreciseEarningsDeposit, RefundDepositIncomeApplication

            self.assertFalse(PreciseEarningsDeposit.objects.filter(income_transaction__order=order).exists())
            self.assertFalse(RefundDepositIncomeApplication.objects.filter(source_transaction__order=order).exists())
        original.refresh_from_db()
        self.assertEqual((original.provider_income, original.posted_at), (original_income, None))
        if selected:
            order.refresh_from_db()
            self.assertEqual(order.funding_terms, funding_terms)
            decision = LicenseRefundVipDecision.objects.get(order=order)
            self.assertEqual((decision.paid_units, decision.refunded_units), (price, 0))
            event_key = f'order:{order.pk}:points'
            if defer_benefits:
                from engagement.license_refund_vip_review import _verify_original_denial

                self.assertEqual(decision.outcome, 'UNKNOWN')
                self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
                self.assertFalse(PointLedger.objects.filter(event_key=event_key).exists())
                deferred = LicenseConsumptionPointsDecision.objects.get(order=order, event_key=event_key)
                self.assertEqual((deferred.outcome, deferred.points_amount), ('UNKNOWN', price))
                _verify_original_denial(order, decision)
            else:
                self.assertEqual(ConsumptionConfirmation.objects.get(order=order).amount, price)
                self.assertEqual(PointLedger.objects.get(event_key=event_key).amount, price)
        with observed():
            period = payment.created_at, payment.created_at + timedelta(days=1)
            self.assertEqual(costs(order.pk, *period),
                             {'provider': old_income + new_income, 'referral': 0, 'gift_compensation': 0, 'coin_units_per_coin': 100})
            self.login(self.provider)
            detail = self.ok(self.client.get(path))
            self.assertEqual((detail['expected_income'], detail['settlement_status'], detail['coin_units_per_coin']),
                             (old_income, 'SETTLED', 100))
            breakdown = self.ok(self.client.get(f'{path}settlement-breakdown/'))
            self.assertEqual((breakdown['totals']['posted_income_raw'], breakdown['coin_units_per_coin']), (old_income, 100))
            self.login(self.boss)
            detail = self.ok(self.client.get(path))
            self.assertEqual((detail['amount'], detail['settlement_status'], detail['coin_units_per_coin']),
                             (price * 10, 'SETTLED', 100))
            self.login(self.admin)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
            self.assertEqual((detail['provider_income'], detail['shop_income'], detail['settlement_status']),
                             (old_income + new_income, store_income, 'SETTLED'))
            self.assertEqual(self.ok(self.client.post(transfer_path, payload, format='json'))['native_transfer_receipt'], receipt)
            if selected:
                from engagement.license_points_review import _verify_award_sources

                self.assertEqual(period_revenue(*period)['paid_units'], price)
                with transaction.atomic():
                    _verify_award_sources(order)
                    OrderOriginalShareTransfer.objects.filter(pk=receipt['event_id']).update(native_wallet_proof=None)
                    self.assertIsNone(period_revenue(*period)['paid_units'])
                    with self.assertRaisesMessage(ValidationError, '原积分入账依据待核对'):
                        _verify_award_sources(order)
                    transaction.set_rollback(True)
                with transaction.atomic():
                    rows = list(order.funding_allocations.order_by('pk'))
                    rows[0].amount, rows[1].amount = rows[0].amount - 1, rows[1].amount + 1
                    OrderFundingAllocation.objects.bulk_update(rows, ['amount'])
                    order.funding_terms = {**funding_terms, 'sources': [
                        [row.pk, row.lot_id, row.kind, row.amount] for row in rows]}
                    order.save(update_fields=['funding_terms'])
                    self.assertEqual(self.client.post(transfer_path, payload, format='json').status_code, 409)
                    self.assertIsNone(period_revenue(*period)['paid_units'])
                    self.assertIsNone(costs(order.pk, *period))
                    with self.assertRaisesMessage(ValidationError, '原积分入账依据待核对'):
                        _verify_award_sources(order)
                    transaction.set_rollback(True)
                order.refresh_from_db(fields=['funding_terms'])
            with transaction.atomic():
                Transaction.objects.filter(pk=payment.pk).update(coin_units_per_coin=10)
                self.assertEqual(self.client.post(transfer_path, payload, format='json').status_code, 409)
                detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
                self.assertEqual((detail['shop_income'], detail['settlement_status']), (None, 'REVIEW'))
                self.assertIsNone(costs(order.pk, *period))
                transaction.set_rollback(True)

    def test_each_person_releases_once_then_order_finalizes(self):
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        self.assertEqual(self.settle(order), [self.provider.pk])
        self.assertEqual(self.settle(order), [])
        self.login(self.provider)
        own = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((own['expected_income'], own['settlement_status'], own['my_assignment_settled']),
                         (3200, 'SETTLED', True))
        self.assertEqual(OrderSegmentPersonSettlement.objects.filter(manifest__order=order).count(), 1)
        self.assertFalse(OrderSegmentSettlementManifest.objects.get(order=order).finalized_at)
        self.submit_and_approve(order, current, replacement)
        self.mature(order)
        self.assertEqual(self.settle(order), [replacement.pk])
        self.assertEqual(self.settle(order), [])
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual((order.provider_income, order.shop_income), (8000, 2000))
        self.assertEqual(OrderSegmentPersonSettlement.objects.filter(manifest__order=order).count(), 2)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='INCOME').count(), 2)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='SHOP_INCOME').count(), 1)
        self.login(self.provider)
        own = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((own['expected_income'], own['settlement_status']), (3200, 'SETTLED'))
        self.assertEqual(own['my_participation_segments'][0]['segment_report']['status'], 'APPROVED')

    def test_open_case_only_blocks_affected_person(self):
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.submit_and_approve(order, current, replacement)
        self.mature(order)
        case = AfterSale.objects.create(order=order, account=order.customer_account, reason='核对',
            affected_provider_account_ids=[self.accounts[self.provider.pk].pk])
        self.assertEqual(self.settle(order), [replacement.pk])
        self.assertEqual(self.settle(order), [])
        case.status = 'RESOLVED'; case.save(update_fields=['status'])
        self.assertEqual(self.settle(order), [self.provider.pk])
        self.assertTrue(OrderSegmentSettlementManifest.objects.get(order=order).finalized_at)

    @integration_gates.segment_transfer
    def test_unverifiable_payment_and_tampered_record_block_credit(self):
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        payment = Transaction.objects.get(order=order, tx_type='PAY')
        payment.amount -= 1; payment.save(update_fields=['amount'])
        with self.assertRaisesMessage(SettlementError, '付款流水不完整'):
            self.settle(order)
        self.assertFalse(OrderSegmentSettlementManifest.objects.filter(order=order).exists())
        payment.amount += 1; payment.save(update_fields=['amount'])
        self.assertEqual(self.settle(order), [self.provider.pk])
        record = OrderSegmentPersonSettlement.objects.get(manifest__order=order)
        record.amount += 1; record.save(update_fields=['amount'])
        with self.assertRaisesMessage(SettlementError, '份额或报单版本发生变化'):
            self.settle(order)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='INCOME').count(), 1)

    def test_income_deposit_uses_payment_snapshot_and_links_both_ledger_sides(self):
        order, replacement, old, current = self.finished_order()
        profile = self.provider.escort_profile
        profile.deposit_mode = 'EARNINGS'; profile.deposit_paid = 0
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        self.assertEqual(self.settle(order), [self.provider.pk])
        record = OrderSegmentPersonSettlement.objects.get(manifest__order=order)
        profile.refresh_from_db()
        self.assertEqual((record.income_transaction.amount, record.deposit_debit.amount,
                          record.deposit_credit.amount, profile.deposit_paid), (3200, -1920, 1920, 1920))
        self.assertEqual(get_wallet(account=self.accounts[self.provider.pk], user=self.provider).balance, 1280)
        self.assertEqual(self.settle(order), [])

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_segment_credit_records_refund_gap_separately_from_ordinary_deposit(self):
        from orders.tests.factories import make_completed_order
        from wallet.models import RefundDepositIncomeApplication, get_platform_wallet
        from wallet.test_refund_deposit_deficit import RefundDepositDeficitTest
        order, replacement, old, current = self.finished_order()
        self.account = self.accounts[self.provider.pk]
        self.profile = self.provider.escort_profile
        self.profile.deposit_mode = 'EARNINGS'; self.profile.deposit_paid = 1000
        self.profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.wallet = get_wallet(account=self.account, user=self.provider)
        self.platform = get_platform_wallet()
        self.platform.balance = 10000; self.platform.save(update_fields=['balance'])
        self.order = make_completed_order(self.boss, self.provider, amount=10000,
            provider_account=self.account, payment_status='PAID')
        deficit = RefundDepositDeficitTest.deficit(self, 200)
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        self.assertEqual(self.settle(order), [self.provider.pk])
        record = OrderSegmentPersonSettlement.objects.get(manifest__order=order)
        application = RefundDepositIncomeApplication.objects.get(source_transaction=record.income_transaction)
        deficit.refresh_from_db(); self.wallet.refresh_from_db(); self.profile.refresh_from_db()
        self.assertEqual((application.applied_amount, deficit.remaining, record.deposit_debit.amount,
                          record.deposit_credit.amount, self.wallet.balance, self.profile.deposit_paid),
                         (200, 0, -1800, 1800, 1200, 2800))
        self.assertEqual(self.settle(order), [])
        repayment = application.repayments.get()
        repayment.amount -= 1; repayment.save(update_fields=['amount'])
        with self.assertRaisesMessage(SettlementError, '收益补押金流水异常'):
            self.settle(order)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_direct_deficit_does_not_hide_unregistered_legacy_recovery(self):
        from orders.models import OrderRefund, RefundRecoveryLine
        from orders.tests.factories import make_completed_order
        from wallet.models import RefundDepositDeficit, get_platform_wallet
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        account = self.accounts[self.provider.pk]
        profile = self.provider.escort_profile
        profile.deposit_mode = 'EARNINGS'; profile.save(update_fields=['deposit_mode'])
        wallet = get_wallet(account=account, user=self.provider)
        platform = get_platform_wallet()
        legacy_order = make_completed_order(self.boss, self.provider, amount=10000,
                                           provider_account=account, payment_status='PAID')
        legacy_refund = OrderRefund.objects.create(order=legacy_order, amount=100, reason='历史退款')
        original = Transaction.objects.create(wallet=wallet, order=legacy_order, tx_type='DEPOSIT', amount=-100,
                                              balance_before=100, balance_after=0)
        reversal = Transaction.objects.create(wallet=wallet, order=legacy_order, tx_type='DEPOSIT', amount=100,
                                              balance_before=0, balance_after=100, reversal_of=original)
        RefundRecoveryLine.objects.create(refund=legacy_refund, original_transaction=original,
                                          reversal_transaction=reversal, wallet=wallet, source='DEPOSIT', amount=100)
        direct_refund = OrderRefund.objects.create(order=legacy_order, amount=200, reason='直接押金退款')
        direct_tx = Transaction.objects.create(wallet=platform, order=legacy_order, tx_type='DEPOSIT_INCOME', amount=-200,
                                               balance_before=200, balance_after=0)
        RefundDepositDeficit.objects.create(refund=direct_refund, profile=profile, account=account,
            amount=200, remaining=200, source_kind='DIRECT', source_store_transaction=direct_tx,
            direct_key=f'{direct_refund.pk}:{profile.pk}')
        with self.assertRaisesMessage(SettlementError, '历史退款押金扣减'):
            self.settle(order)
        self.assertFalse(OrderSegmentPersonSettlement.objects.filter(manifest__order=order).exists())

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_zero_income_settlement_releases_only_that_orders_recovery_permit(self):
        from orders.tests.factories import make_completed_order
        from wallet.models import RefundDepositRecoveryPermit, get_platform_wallet
        from wallet.test_refund_deposit_deficit import RefundDepositDeficitTest
        self.service.commission_rate = 100
        self.service.save(update_fields=['commission_rate'])
        order, replacement, old, current = self.finished_order()
        self.account = self.accounts[self.provider.pk]
        self.profile = self.provider.escort_profile
        self.profile.deposit_mode = 'EARNINGS'; self.profile.deposit_paid = 1000
        self.profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.wallet = get_wallet(account=self.account, user=self.provider)
        self.platform = get_platform_wallet()
        self.platform.balance = 10000; self.platform.save(update_fields=['balance'])
        self.order = make_completed_order(self.boss, self.provider, amount=10000,
            provider_account=self.account, payment_status='PAID')
        deficit = RefundDepositDeficitTest.deficit(self, 200)
        permit = RefundDepositRecoveryPermit.objects.create(profile=self.profile, account=self.account, order=order)
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        self.assertEqual(self.settle(order), [self.provider.pk])
        record = OrderSegmentPersonSettlement.objects.get(manifest__order=order, account=self.account)
        permit.refresh_from_db(); deficit.refresh_from_db()
        self.assertEqual((record.amount, record.income_transaction_id, permit.close_reason,
                          permit.zero_income_settlement_id, deficit.remaining),
                         (0, None, 'ZERO_INCOME_SETTLED', record.pk, 200))
        self.assertEqual(self.settle(order), [])
        from orders.tests.factories import make_order
        from wallet.refund_recovery_order import close_for_zero_settlement
        later_order = make_order(self.boss, provider=self.provider, provider_account=self.account,
                                 status='GRABBED', payment_status='PAID')
        later_permit = RefundDepositRecoveryPermit.objects.create(profile=self.profile, account=self.account,
                                                                   order=later_order)
        with transaction.atomic():
            close_for_zero_settlement(self.profile, record)
        later_permit.refresh_from_db()
        self.assertIsNone(later_permit.closed_at)
        permit.close_reason = 'GAP_PAID'; permit.save(update_fields=['close_reason'])
        with self.assertRaisesMessage(SettlementError, '零收益补差机会凭证异常'):
            self.settle(order)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_service_handoff_keeps_both_permits_until_each_person_settles(self):
        from wallet.test_refund_recovery_grab import RefundRecoveryGrabTest
        from wallet.models import RefundDepositRecoveryPermit
        from orders.models import OrderParticipationSegment
        from orders.tests import test_release_flow as flow
        replacement = self.replacement()
        old_gap = RefundRecoveryGrabTest.add_gap_for(self, self.provider)
        new_gap = RefundRecoveryGrabTest.add_gap_for(self, replacement)
        order = self.new_order()
        order.service_clock_version = 1; order.service_freeze_hours = 72; order.service_deposit_percent = 60
        order.save(update_fields=['service_clock_version', 'service_freeze_hours', 'service_deposit_percent'])
        old_permit = RefundDepositRecoveryPermit.objects.get(order=order, account=self.accounts[self.provider.pk])
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/',
            {'entry_image':flow.screenshot()}, format='multipart'))
        self.ok(self.transfer(order.pk, self.provider, replacement, original_share={
            'retained':4000, 'transferred':6000, 'agreement':'双方确认服务中转单份额'}))
        old_permit.refresh_from_db(); self.assertIsNone(old_permit.closed_at)
        new_permit = RefundDepositRecoveryPermit.objects.get(order=order, account=self.accounts[replacement.pk])
        old = OrderParticipationSegment.objects.get(attribution__order=order,
            provider_account=self.accounts[self.provider.pk], released_at__isnull=False)
        current = OrderParticipationSegment.objects.get(attribution__order=order,
            provider_account=self.accounts[replacement.pk], released_at__isnull=True)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/participation-evidence/',
            {'segment_id':old.pk, 'completion_image':flow.screenshot()}, format='multipart'))
        self.login(replacement)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/participation-start/',
            {'segment_id':current.pk, 'entry_image':flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/',
            {'completion_image':flow.screenshot()}, format='multipart'))
        order.refresh_from_db()
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        self.assertEqual(self.settle(order), [self.provider.pk])
        old_permit.refresh_from_db(); new_permit.refresh_from_db(); old_gap.refresh_from_db(); new_gap.refresh_from_db()
        self.assertEqual((old_permit.close_reason, old_gap.remaining, new_permit.closed_at, new_gap.remaining),
                         ('GAP_PAID', 0, None, 200))
        self.submit_and_approve(order, current, replacement)
        self.mature(order)
        self.assertEqual(self.settle(order), [replacement.pk])
        new_permit.refresh_from_db(); new_gap.refresh_from_db()
        self.assertEqual((new_permit.close_reason, new_gap.remaining), ('GAP_PAID', 0))
        self.assertEqual(OrderSegmentPersonSettlement.objects.filter(manifest__order=order).count(), 2)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_returning_to_same_service_reuses_open_recovery_permit(self):
        from wallet.test_refund_recovery_grab import RefundRecoveryGrabTest
        from wallet.models import RefundDepositRecoveryPermit
        from orders.models import OrderParticipationSegment
        from orders.tests import test_release_flow as flow
        replacement = self.replacement()
        RefundRecoveryGrabTest.add_gap_for(self, self.provider)
        order = self.new_order()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/',
            {'entry_image':flow.screenshot()}, format='multipart'))
        self.ok(self.transfer(order.pk, self.provider, replacement, original_share={
            'retained':4000, 'transferred':6000, 'agreement':'首次转单分配'}))
        middle = OrderParticipationSegment.objects.get(attribution__order=order,
            provider_account=self.accounts[replacement.pk], released_at__isnull=True)
        self.login(replacement)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/participation-start/',
            {'segment_id':middle.pk, 'entry_image':flow.screenshot()}, format='multipart'))
        self.ok(self.transfer(order.pk, replacement, self.provider, original_share={
            'retained':3000, 'transferred':3000, 'agreement':'原陪玩转回继续履约'}))
        rows = RefundDepositRecoveryPermit.objects.filter(order=order, account=self.accounts[self.provider.pk])
        self.assertEqual(rows.count(), 1)
        self.assertIsNone(rows.get().closed_at)
        self.assertEqual(OrderParticipationSegment.objects.filter(attribution__order=order,
            provider_account=self.accounts[self.provider.pk]).count(), 2)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_recovery_service_handoff_requires_segment_settlement_to_be_enabled(self):
        from wallet.test_refund_recovery_grab import RefundRecoveryGrabTest
        from wallet.models import RefundDepositRecoveryPermit
        from orders.tests import test_release_flow as flow
        replacement = self.replacement()
        RefundRecoveryGrabTest.add_gap_for(self, replacement)
        order = self.new_order()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/',
            {'entry_image':flow.screenshot()}, format='multipart'))
        with override_settings(SEGMENT_SETTLEMENT_ENABLED=False):
            result = self.transfer(order.pk, self.provider, replacement, original_share={
                'retained':4000, 'transferred':6000, 'agreement':'分段结算关闭'} )
        self.assertNotEqual(result.data['code'], 0)
        order.refresh_from_db()
        self.assertEqual(order.provider_account_id, self.accounts[self.provider.pk].pk)
        self.assertFalse(RefundDepositRecoveryPermit.objects.filter(order=order).exists())

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_recovery_service_handoff_rolls_back_when_permit_creation_fails(self):
        from wallet.test_refund_recovery_grab import RefundRecoveryGrabTest
        from wallet.models import RefundDepositRecoveryPermit
        from orders.models import OrderOriginalShareTransfer, OrderSegmentFinancialCoverage
        from orders.tests import test_release_flow as flow
        replacement = self.replacement()
        RefundRecoveryGrabTest.add_gap_for(self, replacement)
        order = self.new_order()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/',
            {'entry_image':flow.screenshot()}, format='multipart'))
        before = (order.transactions.count(), order.amount)
        with patch('wallet.refund_recovery_order.reserve', side_effect=ValueError('隔离测试机会写入失败')):
            result = self.transfer(order.pk, self.provider, replacement, original_share={
                'retained':4000, 'transferred':6000, 'agreement':'双方确认转单份额'})
        self.assertNotEqual(result.data['code'], 0)
        order.refresh_from_db()
        self.assertEqual((order.transactions.count(), order.amount), before)
        self.assertEqual(order.provider_account_id, self.accounts[self.provider.pk].pk)
        self.assertFalse(OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())
        self.assertEqual(OrderSegmentFinancialCoverage.objects.get(attribution__order=order).status, 'ACTIVE')
        self.assertFalse(RefundDepositRecoveryPermit.objects.filter(order=order).exists())

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_service_handoff_rejects_existing_permit_for_a_different_order(self):
        from wallet.test_refund_recovery_grab import RefundRecoveryGrabTest
        from wallet.models import RefundDepositRecoveryPermit
        from orders.tests.factories import make_order
        from orders.tests import test_release_flow as flow
        replacement = self.replacement()
        RefundRecoveryGrabTest.add_gap_for(self, replacement)
        account = self.accounts[replacement.pk]
        other = make_order(self.boss, provider=replacement, provider_account=account,
                           status='GRABBED', payment_status='PAID')
        permit = RefundDepositRecoveryPermit.objects.create(profile=replacement.escort_profile,
                                                             account=account, order=other)
        order = self.new_order()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/',
            {'entry_image':flow.screenshot()}, format='multipart'))
        result = self.transfer(order.pk, self.provider, replacement, original_share={
            'retained':4000, 'transferred':6000, 'agreement':'另一订单尚未结算'})
        self.assertNotEqual(result.data['code'], 0)
        order.refresh_from_db(); permit.refresh_from_db()
        self.assertEqual(order.provider_account_id, self.accounts[self.provider.pk].pk)
        self.assertIsNone(permit.closed_at)
        self.assertEqual(RefundDepositRecoveryPermit.objects.filter(account=account, closed_at__isnull=True).count(), 1)

    @skipUnlessDBFeature('has_select_for_update')
    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_simultaneous_service_handoffs_share_one_recovery_permit(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import close_old_connections
        from rest_framework.test import APIClient
        from club_accounts.tokens import issue_account_tokens
        from wallet.test_refund_recovery_grab import RefundRecoveryGrabTest
        from wallet.models import RefundDepositRecoveryPermit
        from orders.models import Order
        from orders.tests import test_release_flow as flow
        replacement = self.replacement()
        RefundRecoveryGrabTest.add_gap_for(self, replacement)
        self.ok(self.recharge())
        self.login(self.boss)
        order_ids = []
        for key in ('service-race-a', 'service-race-b'):
            data = self.ok(self.client.post('/api/orders/create/', {'service_id':self.service.pk,
                'provider_id':self.accounts[self.provider.pk].pk, 'client_request_id':key}, format='json'))
            order_ids.append(data['id'])
        self.login(self.provider)
        for order_id in order_ids:
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                {'entry_image':flow.screenshot()}, format='multipart'))
        token = issue_account_tokens(self.accounts[self.admin.pk])[0]
        old_id, new_id = self.accounts[self.provider.pk].pk, self.accounts[replacement.pk].pk
        barrier = Barrier(2)
        def handoff(order_id):
            close_old_connections()
            try:
                client = APIClient(HTTP_AUTHORIZATION='Bearer '+token)
                barrier.wait(timeout=10)
                return client.post(f'/api/admin/orders/{order_id}/transfer/', {'reason':'并发测试',
                    'transfers':[{'old_provider_id':old_id, 'new_provider_id':new_id,
                        'split_type':'PERCENT', 'split_value':0, 'penalty_amount':0,
                        'original_share':{'retained':4000, 'transferred':6000, 'agreement':'双方确认份额'}}]},
                    format='json').data['code']
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(handoff, order_ids))
        self.assertEqual(sum(code == 0 for code in results), 1)
        self.assertEqual(RefundDepositRecoveryPermit.objects.filter(account_id=new_id, closed_at__isnull=True).count(), 1)
        self.assertEqual(Order.objects.filter(pk__in=order_ids, provider_account_id=new_id).count(), 1)

    def test_unrelated_unready_cash_deposit_does_not_block_other_person(self):
        order, replacement, old, current = self.finished_order()
        profile = self.provider.escort_profile
        profile.deposit_mode = 'CASH'; profile.deposit_paid = 0
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.submit_and_approve(order, current, replacement)
        self.mature(order)
        self.assertEqual(self.settle(order), [replacement.pk])
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        with self.assertRaisesMessage(SettlementError, '现金押金不足'):
            self.settle(order)
        self.assertEqual(OrderSegmentPersonSettlement.objects.filter(manifest__order=order).count(), 1)

    @integration_gates.segment_transfer
    def test_consumption_confirmation_rechecks_finalized_ledger(self):
        from engagement.confirmation import process_order
        from engagement.models import ConsumptionConfirmation
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.submit_and_approve(order, current, replacement)
        self.mature(order)
        self.assertEqual(len(self.settle(order)), 2)
        order.refresh_from_db()
        manifest = OrderSegmentSettlementManifest.objects.get(order=order)
        store = manifest.store_transaction
        store.amount -= 1; store.save(update_fields=['amount'])
        from orders.tests.test_release_flow import settlement_time
        with settlement_time(self.settlement_time), self.assertRaisesMessage(SettlementError, '门店收入流水异常'):
            process_order(order.pk)
        self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())

    def test_referral_is_posted_once_and_reconciled_when_inviter_is_provider(self):
        from engagement.confirmation import process_order
        from orders.tests.test_release_flow import settlement_time
        buyer = self.accounts[self.boss.pk]
        buyer.inviter = self.accounts[self.provider.pk]
        buyer.inviter_commission_rate = 10
        buyer.save(update_fields=['inviter', 'inviter_commission_rate'])
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.submit_and_approve(order, current, replacement)
        self.mature(order)
        with settlement_time(self.settlement_time):
            self.assertTrue(process_order(order.pk))
            self.assertFalse(process_order(order.pk))
        order.refresh_from_db()
        self.assertEqual((order.provider_income, order.inviter_commission, order.shop_income), (8000, 200, 1800))
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='INCOME',
            remark=f'推荐分佣：{order.order_no}', amount=200).count(), 1)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_credit_failure_rolls_back_manifest_and_all_wallet_changes(self):
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.submit_and_approve(order, current, replacement)
        self.mature(order)
        from wallet.models import Wallet
        for provider in (self.provider, replacement):
            get_wallet(account=self.accounts[provider.pk], user=provider)
        before = dict(Wallet.objects.values_list('pk', 'balance'))

        def fail_after_insert(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.startswith('INSERT INTO ' + connection.ops.quote_name(OrderSegmentPersonSettlement._meta.db_table)):
                self.assertEqual(Transaction.objects.filter(order=order, tx_type='INCOME').count(), 2)
                self.assertEqual(OrderSegmentPersonSettlement.objects.filter(manifest__order=order).count(), 2)
                raise SettlementError('模拟批量入账后失败')
            return result

        with connection.execute_wrapper(fail_after_insert):
            with self.assertRaisesMessage(SettlementError, '模拟批量入账后失败'):
                self.settle(order)
        self.assertFalse(OrderSegmentSettlementManifest.objects.filter(order=order).exists())
        self.assertFalse(Transaction.objects.filter(order=order, tx_type='INCOME').exists())
        self.assertEqual(dict(Wallet.objects.values_list('pk', 'balance')), before)

        # 重试时欠款已补清但许可未关，仍须用实际入账回执关闭许可。
        from wallet.models import RefundDepositRecoveryPermit
        account = self.accounts[self.provider.pk]
        permit = RefundDepositRecoveryPermit.objects.create(profile=self.provider.escort_profile,
                                                             account=account, order=order)
        self.assertEqual(len(self.settle(order)), 2)
        permit.refresh_from_db()
        self.assertEqual(permit.close_reason, 'GAP_PAID')
        person = OrderSegmentPersonSettlement.objects.get(manifest__order=order, account=account)
        self.assertEqual(permit.income_application.source_transaction_id, person.income_transaction_id)
        self.assertEqual(self.settle(order), [])

    @integration_gates.segment_transfer
    def test_scheduler_releases_individual_shares_and_confirms_consumption(self):
        from engagement.tasks import confirm_due_consumption
        from engagement.models import ConsumptionConfirmation
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(OrderSegmentPersonSettlement.objects.filter(manifest__order=order).count(), 1)
        self.assertEqual(confirm_due_consumption(), 0)
        self.submit_and_approve(order, current, replacement)
        self.mature(order)
        self.assertEqual(confirm_due_consumption(), 1)
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertTrue(order.settled_at)
        self.assertTrue(ConsumptionConfirmation.objects.filter(order=order).exists())
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='INCOME').count(), 2)

    @integration_gates.segment_transfer
    def test_protection_blocks_old_refund_even_after_payout_switch_is_disabled(self):
        from orders.refunds import RefundError, build_refund_plan
        from orders.services import refund_to_customer
        from orders.models import Order
        order, replacement, old, current = self.finished_order()
        self.submit_and_approve(order, old, self.provider)
        self.mature(order)
        self.assertEqual(self.settle(order), [self.provider.pk])
        with override_settings(SEGMENT_SETTLEMENT_ENABLED=False, SEGMENT_SETTLEMENT_ENFORCE_ENABLED=True,
                               SEGMENT_ECONOMICS_CAPTURE_ENABLED=False, SEGMENT_ECONOMICS_ENFORCE_ENABLED=False):
            with self.assertRaisesMessage(RefundError, '本单逐段退款分摊及资金处理待核对'):
                build_refund_plan(order, refund_amount=10)
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=order.pk)
                with self.assertRaisesMessage(RefundError, '本单逐段退款分摊及资金处理待核对'):
                    refund_to_customer(locked, refund_amount=10)
                from orders.services import settle_order
                self.assertEqual(settle_order(locked), [])
        with override_settings(SEGMENT_SETTLEMENT_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=False,
                               SEGMENT_ECONOMICS_CAPTURE_ENABLED=False, SEGMENT_ECONOMICS_ENFORCE_ENABLED=False):
            with self.assertRaisesMessage(RefundError, '本单逐段退款分摊及资金处理待核对'):
                build_refund_plan(order, refund_amount=10)
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=order.pk)
                self.assertEqual(settle_order(locked), [])
        self.assertFalse(order.refund_records.exists())
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='INCOME').count(), 1)
