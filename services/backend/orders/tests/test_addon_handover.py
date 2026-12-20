import os
from datetime import timedelta
from unittest import skipUnless

from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from engagement.models import PointFundingLot
from orders.models import (AfterSale, Order, OrderAddonHandover, OrderAddonIntent, OrderAddonPayment,
                           OrderAddonSettlement, OrderOriginalShareTransfer, OrderParticipationSegment, OrderProvider,
                           OrderSegmentFinancialSnapshot)
from orders.tests import test_addon_intents
from orders.tests.factories import make_provider
from orders.tests.test_addon_configuration import staff_client
from orders.tests.test_addon_offers import authenticated
from wallet.models import SystemConfig, Transaction, WALLET_COIN_UNITS_KEY
from wallet.money import COIN_HUNDREDTHS
from wallet.services import get_wallet


@override_settings(
    ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    SEGMENT_STANDARD_TRANSFER_ENABLED=True, SEGMENT_REPORT_ENABLED=True, SEGMENT_SETTLEMENT_ENABLED=True,
    PRESTART_SCOPE_SNAPSHOT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
    SERVICE_POINTS_CHECKOUT_TESTING=True, SERVICE_POINTS_FUNDING_TESTING=True, SERVICE_POINTS_ASSIGN_TESTING=True,
    SERVICE_POINTS_REPORT_TESTING=True, SERVICE_POINTS_SETTLEMENT_TESTING=True, SERVICE_ORDINARY_FUNDING_TESTING=True,
    SERVICE_ORDINARY_TRANSFER_FUNDING_TESTING=True,
    ORDINARY_TRANSFER_REFUND_PREVIEW_INTERNAL_TESTING=True, ORDINARY_TRANSFER_REFUND_AGREEMENT_INTERNAL_TESTING=True,
    NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
    ADDON_PAYMENT_INTERNAL_TESTING=True, ADDON_HANDOVER_INTERNAL_TESTING=True,
    LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class RefundedSameSeatHandoverReadTest(TestCase):
    def test_original_ticket_after_verified_main_refund(self):
        self.exercise_refund()

    def test_ticket_signed_after_the_other_seat_main_refund(self):
        self.exercise_refund(versions_before_refund=0)

    def test_older_ticket_survives_the_adoption_of_a_later_version(self):
        self.exercise_refund(versions_before_refund=2)

    def exercise_refund(self, *, versions_before_refund=1):
        from unittest.mock import patch
        from rest_framework.test import APIClient
        from club_accounts.services import get_or_create_account_for_legacy_user
        from orders.models import (GameCategory, OrderTransferNegotiationEvidence, ServiceAddonConfiguration,
                                   ServiceAddonPriceOption)
        from orders.negotiation_transfer_evidence import _digest as transfer_digest
        from orders.negotiation_transfer_preview import preview_locked
        from orders.tests.factories import make_service
        from orders.tests.test_segment_financial_capture import SegmentStandardTeamTransferTest
        from orders.tests.test_staff_team_dispatch import screenshot

        flow = SegmentStandardTeamTransferTest(
            methodName='test_fixed_team_transfer_preserves_other_seat_and_full_order_denominator')
        flow.setUp()
        flow.client = APIClient()
        self.addCleanup(flow.doCleanups)
        role = flow.staff.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit']
        role.save(update_fields=['permissions'])
        game = GameCategory.objects.create(name='同席回读隔离测试')
        flow.service.game_category = game
        flow.service.price = 5000
        flow.service.save(update_fields=['game_category', 'price'])
        addon = make_service(name='同席原加购', is_addon=True, game_category=game)
        config = ServiceAddonConfiguration.objects.create(service=flow.service, addon=addon,
                                                             enabled=True, condition_mode='NONE', version=1)
        ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=1000)
        source, other, target = flow.providers
        source_id, target_id = (flow.accounts[actor.pk].pk for actor in (source, target))
        for actor in flow.providers:
            actor.escort_profile.service_items.add(flow.service)
        if versions_before_refund == 2:
            later = make_provider(deposit_paid=40000)
            later_account = get_or_create_account_for_legacy_user(later)
            flow.accounts[later.pk] = later_account
            later.escort_profile.account = later_account
            later.escort_profile.save(update_fields=['account'])
            later.escort_profile.service_items.add(flow.service)
        PointFundingLot.objects.create(account=flow.accounts[flow.boss.pk], source_key='same-seat-principal',
                                       kind='PREPAID', remaining=100000)

        def post(actor, path, body, *, form='json'):
            flow.auth(actor)
            response = flow.client.post(path, body, format=form)
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data['data']

        created = post(flow.boss, '/api/orders/create/', {'service_id': flow.service.pk,
            'provider_ids': [source_id, flow.accounts[other.pk].pk], 'client_request_id': 'same-seat-main'})
        order = Order.objects.get(pk=created['id'])
        base = f'/api/orders/orders/{order.pk}/'
        admin = f'/api/admin/orders/{order.pk}/'
        for actor in (source, other):
            post(actor, base + 'start/', {'entry_image': screenshot()}, form='multipart')
        intents = base + 'addons/intents/'
        intent = post(flow.boss, intents, {'addon_id': addon.pk, 'unit': 'HOUR', 'quantity': 1,
            'configuration_version': 1, 'provider_account_id': source_id, 'request_id': 'same-seat-addon',
            'expected_amount': 1000, 'gift_balance_amount': 0, 'compensation_balance_amount': 0})
        payment_id = post(flow.boss, intents + f"{intent['id']}/pay/", {})['payment_id']
        suffix = f'addons/payments/{payment_id}/handovers/'

        def move(outgoing, incoming, retained, transferred):
            incoming_id = flow.accounts[incoming.pk].pk
            post(flow.staff, admin + 'transfer/', {'reason': '隔离同席交接', 'transfers': [{
                'old_provider_id': flow.accounts[outgoing.pk].pk, 'new_provider_id': incoming_id,
                'original_share': {'retained': retained, 'transferred': transferred, 'agreement': '三方核实履约'}}]})
            segment = OrderParticipationSegment.objects.get(attribution__order=order, provider_account_id=incoming_id)
            post(incoming, base + 'participation-start/', {'segment_id': segment.pk, 'entry_image': screenshot()},
                 form='multipart')
            return segment

        def sign(outgoing, incoming, retained, request_id):
            ticket = post(flow.staff, admin + suffix, {'request_id': request_id,
                'target_provider_account_id': flow.accounts[incoming.pk].pk, 'retained_basis_raw': retained,
                'completed_work': '原段已完成', 'remaining_work': '剩余由同席接替'})
            for actor in (flow.boss, outgoing, incoming):
                post(actor, base + suffix + f"{ticket['id']}/decision/", {'accepted': True})
            return ticket['id']

        segment = move(source, target, 2000, 3000)
        if versions_before_refund:
            first = sign(source, target, 300, 'same-seat-handover')
        if versions_before_refund == 2:
            move(target, later, 1000, 2000)
            second = sign(target, later, 200, 'same-seat-handover-second')

        def read_only(execute, sql, params, many, context):
            self.assertIn(sql.lstrip().split(maxsplit=1)[0].upper(), {'SELECT', 'SAVEPOINT', 'RELEASE'}, sql)
            self.assertNotIn('FOR UPDATE', sql.upper())
            return execute(sql, params, many, context)

        def get(actor):
            flow.auth(actor)
            with connection.execute_wrapper(read_only):
                return flow.client.get(base + suffix)

        actors = (flow.boss, source, target, later) if versions_before_refund == 2 else (flow.boss, source, target)
        original = [get(actor).data['data'] for actor in actors]
        affected = (source, target) if versions_before_refund == 1 else (other,)
        affected_ids = [flow.accounts[actor.pk].pk for actor in affected]
        # The scoped case entry requires MySQL. Keep its ownership checks active on SQLite.
        with patch('orders.ordinary_transfer_capability.enabled', return_value=True):
            case = post(flow.staff, '/api/admin/aftersales/open-negotiation/', {
                'order_id': order.pk, 'reason': '协商退还主单本金', 'affected_provider_account_ids': affected_ids,
                'affected_segment_ids': list(OrderParticipationSegment.objects.filter(
                    attribution__order=order, provider_account_id__in=affected_ids).values_list('pk', flat=True)),
                'client_request_id': 'same-seat-main-case'})
        with transaction.atomic():
            terms = preview_locked(case['id'], 1000)['provider_terms']
        case_url = f"/api/admin/aftersales/{case['id']}/"
        proposal = post(flow.staff, case_url + 'negotiation-proposal/', {
            'request_id': 'same-seat-main-plan', 'expected_version': 0, 'refund_units': 1000,
            'provider_terms': [{'account_id': term['account_id'], 'retained_units': term['retained_units']}
                               for term in terms], 'explanation': '同意原路退还主单本金'})
        for actor in (flow.boss, *affected):
            post(actor, base + 'negotiation-proposal/', {'proposal_id': proposal['id'], 'accepted': True})
        post(flow.staff, case_url + 'negotiation-execution/', {
            'proposal_id': proposal['id'], 'client_request_id': 'same-seat-main-refund'})
        refund = order.refund_records.get()
        payment = OrderAddonPayment.objects.get(pk=payment_id)
        credit = refund.negotiation_execution.customer_transaction
        self.assertEqual((refund.amount, credit.amount, payment.buyer_transaction.amount), (1000, 1000, -1000))
        self.assertFalse(payment.refund_records.exists())
        if not versions_before_refund:
            first = sign(source, target, 300, 'same-seat-handover-postmain')
            for actor in actors:
                data = get(actor)
                self.assertEqual(data.status_code, 200, data.data)
                item, = data.data['data']
                self.assertEqual(item['id'], first)
                if actor != flow.boss:
                    self.assertEqual([share['provider_account_id'] for share in item['shares']], [flow.accounts[actor.pk].pk])
            self.assertEqual(get(other).data['data'], [])
            return
        self.assertEqual([get(actor).data['data'] for actor in actors], original)
        self.assertEqual(get(other).data['data'], [])
        if versions_before_refund == 2:
            self.assertEqual([[item['id'] for item in rows] for rows in original],
                             [[second, first], [first], [second, first], [second]])
            return
        self.assertEqual([[row['provider_account_id'] for row in items[0]['shares']]
                          for items in original[1:]], [[source_id], [target_id]])
        self.assertEqual([[row['account_id'] for row in items[0]['decisions']]
                          for items in original[1:]], [[source_id], [target_id]])

        execution = refund.negotiation_execution
        main_payment = order.transactions.get(tx_type='PAY')
        evidence = OrderTransferNegotiationEvidence.objects.get(order=order, execution=execution)
        original_sources = evidence.snapshot['return_sources']
        self.assertEqual(original_sources, {'PREPAID': refund.amount, 'GIFT': 0, 'COMPENSATION': 0})
        wrong_sources = {'PREPAID': refund.amount - 10, 'GIFT': 10, 'COMPENSATION': 0}
        self.assertEqual(sum(wrong_sources.values()), refund.amount)
        wrong_snapshot = {**evidence.snapshot, 'return_sources': wrong_sources}
        corruptions = (
            ('main credit unit', Transaction.objects.filter(pk=credit.pk),
             {'coin_units_per_coin': COIN_HUNDREDTHS}),
            ('add-on debit unit', Transaction.objects.filter(pk=payment.buyer_transaction_id),
             {'coin_units_per_coin': COIN_HUNDREDTHS}),
            ('main returned source', order.funding_allocations.all(), {'refunded_amount': 0}),
            ('refund time precedes handover', order.refund_records.all(), {'created_at': segment.accepted_at}),
            ('main agreement evidence', OrderTransferNegotiationEvidence.objects.filter(order=order),
             {'snapshot_hash': '0' * 64}),
            ('original seat', OrderParticipationSegment.objects.filter(pk=segment.pk), {'slot': 2}),
            ('main debit', order.transactions.filter(pk=main_payment.pk),
             {'amount': main_payment.amount + 10, 'balance_after': main_payment.balance_after + 10}),
            ('main debit unit', order.transactions.filter(pk=main_payment.pk),
             {'coin_units_per_coin': COIN_HUNDREDTHS}),
            ('main execution share', execution.shares.filter(account_id=source_id),
             {'coin_units_per_coin': COIN_HUNDREDTHS}),
            ('invalid precise basis', type(execution.proposal).objects.filter(pk=execution.proposal_id),
             {'precise_basis': ['corrupt']}),
            ('original returned category', OrderTransferNegotiationEvidence.objects.filter(pk=evidence.pk),
             {'snapshot': wrong_snapshot, 'snapshot_hash': transfer_digest(wrong_snapshot)}),
        )
        for label, query, changes in corruptions:
            with self.subTest(evidence=label), transaction.atomic():
                query.update(**changes)
                for actor in actors:
                    response = get(actor)
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn('待核对', str(response.data))
                    self.assertNotIn('data', response.data)
                self.assertEqual(get(other).data['data'], [])
                transaction.set_rollback(True)

        for actor in actors:
            account = flow.accounts[actor.pk]
            type(account).objects.filter(pk=account.pk).update(business_cycle=account.business_cycle + 1)
            account.refresh_from_db()
            self.assertEqual(get(actor).data['data'], [])


@override_settings(ADDON_PAYMENT_INTERNAL_TESTING=True, ADDON_REFUND_EXECUTION_INTERNAL_TESTING=True,
                   ADDON_HANDOVER_INTERNAL_TESTING=True,
                   LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class AddonHandoverTests(TestCase):
    def setUp(self):
        self.fixture = test_addon_intents.AddonIntentTests(methodName='test_boss_intent_records_sources_snapshot_and_idempotency_without_payment')
        self.fixture.setUp()
        fixture = self.fixture
        fixture.provider_user.escort_profile.account = fixture.provider
        fixture.provider_user.escort_profile.save(update_fields=['account'])
        fixture.config.condition_mode = 'NONE'
        fixture.config.conditions = ''
        fixture.config.save(update_fields=['condition_mode', 'conditions'])
        fixture.order.escort_mode = Order.EscortMode.DOUBLE
        fixture.order.required_provider_count = 2
        fixture.order.save(update_fields=['escort_mode', 'required_provider_count'])
        fixture.segment.original_share = 5000
        fixture.segment.provider_business_cycle = fixture.provider.business_cycle
        fixture.segment.save(update_fields=['original_share', 'provider_business_cycle'])
        OrderProvider.objects.filter(order=fixture.order, provider_account=fixture.provider).update(
            settlement_base=5000, provider_income=4000)
        OrderSegmentFinancialSnapshot.objects.filter(segment=fixture.segment).update(incoming_basis=5000, income_at_entry=4000)
        second_user = make_provider()
        self.second, self.second_client = authenticated(second_user)
        second_user.escort_profile.account = self.second
        second_user.escort_profile.save(update_fields=['account'])
        OrderProvider.objects.create(order=fixture.order, provider=second_user, provider_account=self.second,
                                     settlement_base=5000, commission_rate=30, provider_income=3500)
        self.second_segment = OrderParticipationSegment.objects.create(attribution=fixture.segment.attribution,
            provider_account=self.second, provider_business_cycle=self.second.business_cycle,
            slot=2, original_share=5000, accepted_at=timezone.now(), started_at=timezone.now())
        OrderSegmentFinancialSnapshot.objects.create(segment=self.second_segment, incoming_basis=5000,
            commission_type='PERCENT', commission_rate=30, commission_fixed=0, income_at_entry=3500)
        response = fixture.client.post(fixture.url, fixture.payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        wallet = get_wallet(account=fixture.boss, user=fixture.boss_user)
        wallet.balance = 3000
        wallet.save(update_fields=['balance'])
        for kind, amount in [('PREPAID', 1600), ('GIFT', 900), ('COMPENSATION', 500)]:
            PointFundingLot.objects.create(account=fixture.boss, source_key=f'handover-{kind}',
                                           kind=kind, remaining=amount)
        paid = fixture.client.post(fixture.url + f"{response.data['data']['id']}/pay/", {}, format='json')
        self.assertEqual(paid.status_code, 200, paid.data)
        self.payment_id = paid.data['data']['payment_id']
        self.staff = staff_client(['order:view', 'order:dispatch'])
        self.staff_url = f'/api/admin/orders/{fixture.order.pk}/addons/payments/{self.payment_id}/handovers/'
        self.user_url = f'/api/orders/orders/{fixture.order.pk}/addons/payments/{self.payment_id}/handovers/'
        self.body = {'request_id': 'handover-1', 'target_provider_account_id': self.second.pk,
                     'retained_basis_raw': 600, 'completed_work': '甲完成前两局', 'remaining_work': '乙接替剩余三局'}

    def create(self, body=None):
        result = self.staff.post(self.staff_url, body or self.body, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        return result.data['data']

    def agree(self, proposal_id, clients):
        url = self.user_url + f'{proposal_id}/decision/'
        return [client.post(url, {'accepted': True}, format='json') for client in clients]

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_list_projection_preserves_original_creation_and_vote_receipts(self):
        original = self.create()
        self.assertEqual(original['retained_basis_raw'], 600)
        actors = (self.fixture.client, self.fixture.provider_client, self.second_client)
        for vote in self.agree(original['id'], actors):
            self.assertEqual(vote.status_code, 200, vote.data)
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})

        old_number = self.create()
        self.assertEqual((old_number['id'], old_number.get('coin_units_per_coin'), old_number['retained_basis_raw']),
                         (original['id'], 10, 600))
        views = [(self.staff, self.staff_url), (self.fixture.client, self.user_url),
                 (self.fixture.provider_client, self.user_url), (self.second_client, self.user_url)]
        for client, url in views:
            result = client.get(url)
            self.assertEqual(result.status_code, 200, result.data)
            item, = result.data['data']
            self.assertEqual((item['id'], item['coin_units_per_coin'], item['source_basis_before_raw'],
                              item['retained_basis_raw'], item['transferred_basis_raw']), (original['id'], 100, 15000, 6000, 9000))
            self.assertEqual([(row['basis_raw'], row['income_raw']) for row in item['shares']], [(6000, 4800), (9000, 6300)])
        for result in self.agree(original['id'], actors):
            self.assertEqual(result.status_code, 200, result.data)
            item = result.data['data']
            self.assertEqual((item['id'], item['coin_units_per_coin'], item['retained_basis_raw']), (original['id'], 10, 600))
        row = OrderAddonHandover.objects.get(pk=original['id'])
        self.assertEqual((row.retained_basis, row.transferred_basis, row.status), (600, 900, 'ACCEPTED'))

    def test_same_seat_accepted_handover_requires_original_read_evidence(self):
        proposal = self.create()
        participants = (self.fixture.client, self.fixture.provider_client, self.second_client)
        for vote in self.agree(proposal['id'], participants):
            self.assertEqual(vote.status_code, 200, vote.data)
        ticket = OrderAddonHandover.objects.get(pk=proposal['id'])

        # Model the independent participation facts left by an ordinary service transfer.
        source, target = self.fixture.segment, self.second_segment
        boundary = ticket.created_at - timedelta(microseconds=1)
        source.released_at = target.accepted_at = boundary
        target.started_at = boundary
        target.slot = source.slot
        source.save(update_fields=['released_at'])
        target.save(update_fields=['accepted_at', 'started_at', 'slot'])
        original_transfer = OrderOriginalShareTransfer.objects.create(
            previous_segment=source, next_segment=target, original_share_before=10000,
            retained_share=5000, transferred_share=5000, operator=ticket.created_by,
            agreement='原席分账', created_at=boundary)
        valid = self.fixture.provider_client.get(self.user_url)
        self.assertEqual(valid.status_code, 200, valid.data)
        self.assertEqual([share['segment_id'] for share in valid.data['data'][0]['shares']], [source.pk])

        wrong_seat = OrderParticipationSegment.objects.create(
            attribution=source.attribution, provider_account=target.provider_account,
            provider_business_cycle=target.provider_business_cycle, slot=2,
            original_share=5000, accepted_at=boundary)
        transfers = OrderOriginalShareTransfer.objects.filter(pk=original_transfer.pk)
        payments = OrderAddonPayment.objects.filter(pk=ticket.payment_id)
        intents = OrderAddonIntent.objects.filter(pk=ticket.payment.intent_id)
        debits = Transaction.objects.filter(pk=ticket.payment.buyer_transaction_id)

        def snapshot():
            return (list(transfers.values()), list(payments.values()), list(intents.values()), list(debits.values()),
                    list(ticket.shares.order_by('pk').values()), list(ticket.decisions.order_by('pk').values()))

        def read_only(execute, sql, params, many, context):
            self.assertNotIn(sql.lstrip().split(maxsplit=1)[0].upper(), {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'})
            return execute(sql, params, many, context)

        original = snapshot()
        corruptions = (
            ('missing transfer', transfers.delete),
            ('transfer target differs', lambda: transfers.update(next_segment=wrong_seat)),
            ('payment unit differs', lambda: intents.update(confirmation_coin_units_per_coin=COIN_HUNDREDTHS)),
        )
        for label, corrupt in corruptions:
            with self.subTest(evidence=label), transaction.atomic():
                corrupt()
                before = snapshot()
                for client in participants:
                    with connection.execute_wrapper(read_only):
                        response = client.get(self.user_url)
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn('待核对', str(response.data))
                    self.assertNotIn('data', response.data)
                self.assertEqual(snapshot(), before)
                transaction.set_rollback(True)
        self.assertEqual(snapshot(), original)

    def test_only_original_buyer_and_participation_cycles_can_list_proposal(self):
        from club_accounts.tokens import issue_account_tokens

        proposal = self.create()
        for account, client in ((self.fixture.boss, self.fixture.client),
                                (self.fixture.provider, self.fixture.provider_client), (self.second, self.second_client)):
            response = client.get(self.user_url)
            self.assertEqual([row['id'] for row in response.data['data']], [proposal['id']])
            type(account).objects.filter(pk=account.pk).update(business_cycle=account.business_cycle + 1)
            account.refresh_from_db()
            token, _ = issue_account_tokens(account)
            response = client.get(self.user_url, HTTP_AUTHORIZATION=f'Bearer {token}')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data'], [])
            decision_url = self.user_url + f"{proposal['id']}/decision/"
            rejected = client.post(decision_url, {'accepted': True}, format='json', HTTP_AUTHORIZATION=f'Bearer {token}')
            self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertFalse(OrderAddonHandover.objects.get(pk=proposal['id']).decisions.exclude(accepted__isnull=True).exists())
        self.assertEqual([row['id'] for row in self.staff.get(self.staff_url).data['data']], [proposal['id']])

    def test_unknown_buyer_cycle_does_not_authorize_listing(self):
        from club_accounts.tokens import issue_account_tokens

        self.create()
        account = self.fixture.boss
        type(account).objects.filter(pk=account.pk).update(business_cycle=0)
        Order.objects.filter(pk=self.fixture.order.pk).update(business_cycle=0)
        account.refresh_from_db()
        token, _ = issue_account_tokens(account)
        response = self.fixture.client.get(self.user_url, HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data'], [])

    def test_vote_rechecks_identity_after_rebuilding_the_proposal(self):
        from unittest.mock import patch
        from orders.addon_handover import current_responsibilities

        proposal = self.create()
        buyer = self.fixture.boss

        def retire_while_checking_payment(*args, **kwargs):
            result = current_responsibilities(*args, **kwargs)
            type(buyer).objects.filter(pk=buyer.pk).update(business_cycle=buyer.business_cycle + 1)
            return result

        with patch('orders.addon_handover.current_responsibilities', side_effect=retire_while_checking_payment):
            response, = self.agree(proposal['id'], (self.fixture.client,))
        self.assertEqual(response.status_code, 403, response.data)
        self.assertIsNone(OrderAddonHandover.objects.get(pk=proposal['id']).decisions.get(account=buyer).accepted)

    def test_vote_rejects_loss_of_the_unit_recorded_in_the_original_audit(self):
        from console.models import AdminAuditLog

        proposal = self.create()
        audit = AdminAuditLog.objects.get(resource='addon-handover', object_id=str(proposal['id']))
        audit.request_body.update(coin_units_per_coin=100, retained_basis_raw=6000)
        audit.save(update_fields=['request_body'])

        response, = self.agree(proposal['id'], (self.fixture.client,))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(OrderAddonHandover.objects.get(pk=proposal['id']).decisions.exclude(accepted__isnull=True).exists())

    def test_refund_basis_remainder_never_exceeds_any_person_or_segment(self):
        from orders.addon_refund import _allocate_refund_basis, _allocate_segment_burden
        # Naively giving the entire tail to ID 3 produces 2 against its
        # remaining capacity of 1. Largest remainder keeps every share valid.
        allocated = _allocate_refund_basis(10, [(1, 5), (2, 5), (3, 1)])
        self.assertEqual(allocated, {1: 5, 2: 4, 3: 1})
        self.assertEqual(sum(allocated.values()), 10)
        entries = [{'segment_id': 1, 'basis': 100, 'burden_capacity': 100, 'refund_basis': 60},
                   {'segment_id': 2, 'basis': 40, 'burden_capacity': 40, 'refund_basis': 30}]
        self.assertEqual(_allocate_segment_burden(entries, 100, [2, 1]), 0)
        self.assertEqual([row['burden'] for row in entries], [60, 40])
        self.assertEqual(_allocate_segment_burden(entries, 150, [2, 1]), 10)
        self.assertEqual([row['burden'] for row in entries], [100, 40])

    def test_all_parties_approve_actual_split_and_later_handover_preserves_history(self):
        proposal = self.create()
        self.assertEqual(proposal['status'], 'PENDING')
        self.assertEqual([(item['basis_raw'], item['income_raw']) for item in proposal['shares']], [(600, 480), (900, 630)])
        self.assertEqual(self.staff.post(self.staff_url, self.body, format='json').data['data']['id'], proposal['id'])
        responses = self.agree(proposal['id'], [self.fixture.provider_client, self.fixture.client, self.second_client])
        self.assertEqual([row.data['data']['status'] for row in responses], ['PENDING', 'PENDING', 'ACCEPTED'])
        from orders.addon_handover import current_responsibilities
        payment = OrderAddonHandover.objects.get(pk=proposal['id']).payment
        _, shares = current_responsibilities(payment)
        self.assertEqual([(row['provider_id'], row['basis'], row['income'], row['is_current']) for row in shares],
                         [(self.fixture.provider.pk, 600, 480, False), (self.second.pk, 900, 630, True)])
        self.assertEqual(payment.intent.provider_id, self.fixture.provider.pk)
        next_body = {'request_id': 'handover-2', 'target_provider_account_id': self.fixture.provider.pk,
                     'retained_basis_raw': 400, 'completed_work': '乙完成两局', 'remaining_work': '甲接替最后一局'}
        second = self.create(next_body)
        self.assertEqual([row.status_code for row in self.agree(second['id'],
            [self.fixture.client, self.second_client, self.fixture.provider_client])], [200, 200, 200])
        _, shares = current_responsibilities(payment)
        self.assertEqual([(row['basis'], row['income'], row['is_current']) for row in shares],
                         [(600, 480, False), (400, 280, False), (500, 400, True)])
        self.assertFalse(OrderAddonSettlement.objects.filter(payment=payment).exists())

    def test_only_main_order_participants_can_be_assigned_and_every_party_has_to_agree(self):
        denied = self.fixture.denied.post(self.staff_url, self.body, format='json')
        self.assertEqual(denied.status_code, 403)
        invalid = self.staff.post(self.staff_url, {**self.body, 'target_provider_account_id': self.fixture.other.pk}, format='json')
        self.assertEqual(invalid.status_code, 400, invalid.data)
        proposal = self.create()
        url = self.user_url + f"{proposal['id']}/decision/"
        self.assertEqual(self.fixture.other_client.post(url, {'accepted': True}, format='json').status_code, 404)
        self.assertEqual(self.fixture.provider_client.post(url, {'accepted': True}, format='json').data['data']['status'], 'PENDING')
        self.assertEqual(self.second_client.post(url, {'accepted': False}, format='json').data['data']['status'], 'REJECTED')
        self.assertEqual(self.fixture.client.post(url, {'accepted': True}, format='json').status_code, 400)
        self.assertEqual(self.create({**self.body, 'request_id': 'replacement'})['version'], 2)

    def test_target_leaves_main_order_before_final_confirmation(self):
        proposal = self.create()
        url = self.user_url + f"{proposal['id']}/decision/"
        self.assertEqual(self.fixture.client.post(url, {'accepted': True}, format='json').status_code, 200)
        self.assertEqual(self.fixture.provider_client.post(url, {'accepted': True}, format='json').status_code, 200)
        self.second_segment.released_at = timezone.now()
        self.second_segment.save(update_fields=['released_at'])
        self.assertEqual(self.second_client.post(url, {'accepted': True}, format='json').status_code, 400)
        self.assertEqual(OrderAddonHandover.objects.get(pk=proposal['id']).status, 'PENDING')
        # A stale proposal can still be declined so it does not block settlement indefinitely.
        self.assertEqual(self.second_client.post(url, {'accepted': False}, format='json').data['data']['status'], 'REJECTED')

    def test_affected_open_aftersale_blocks_handover_until_resolved(self):
        case = AfterSale.objects.create(order=self.fixture.order, account=self.fixture.boss, reason='乙的售后',
                                        affected_provider_account_ids=[self.second.pk])
        result = self.staff.post(self.staff_url, self.body, format='json')
        self.assertEqual(result.status_code, 400, result.data)
        case.status = 'RESOLVED'
        case.save(update_fields=['status'])
        self.assertEqual(self.create()['status'], 'PENDING')

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '加购退款整单补资与押金缺口保护属正式资金链深水区（18-盘点 加购退款补资/押金扣减待联调）；最终联调启用')
    def test_refund_waits_when_it_needs_another_addon_with_pending_handover(self):
        payload = {**self.fixture.payload, 'request_id': 'second-for-refund', 'quantity': 1,
                   'expected_amount': 500, 'gift_balance_amount': 100, 'compensation_balance_amount': 0}
        intent = self.fixture.client.post(self.fixture.url, payload, format='json')
        self.assertEqual(intent.status_code, 200, intent.data)
        payment = self.fixture.client.post(self.fixture.url + f"{intent.data['data']['id']}/pay/", {}, format='json')
        self.assertEqual(payment.status_code, 200, payment.data)
        other_id = payment.data['data']['payment_id']
        other_staff = f'/api/admin/orders/{self.fixture.order.pk}/addons/payments/{other_id}/handovers/'
        pending = self.staff.post(other_staff, {**self.body, 'request_id': 'other-pending',
            'retained_basis_raw': 100}, format='json')
        self.assertEqual(pending.status_code, 200, pending.data)
        case = AfterSale.objects.create(order=self.fixture.order, account=self.fixture.boss, reason='原加购退款')
        staff = staff_client(['order:view', 'order:refund', 'order:settle'])
        refund_url = f'/api/admin/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        proposal = staff.post(refund_url, {'request_id': 'needs-other-income', 'amount_raw': 1500,
                                          'case_id': case.pk, 'explanation': '原加购未履约'}, format='json')
        self.assertEqual(proposal.status_code, 200, proposal.data)
        proposal_id = proposal.data['data']['id']
        decision = f'/api/orders/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/{proposal_id}/'
        for client in (self.fixture.client, self.fixture.provider_client):
            response = client.post(decision, {'accepted': True}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        execute = refund_url + f'{proposal_id}/execute/'
        blocked = staff.post(execute, {}, format='json')
        self.assertEqual(blocked.status_code, 400, blocked.data)
        self.assertIn('等待确认', str(blocked.data))
        from orders.models import OrderAddonRefund
        self.assertFalse(OrderAddonRefund.objects.filter(proposal_id=proposal_id).exists())
        cancel = (f'/api/orders/orders/{self.fixture.order.pk}/addons/payments/{other_id}/handovers/'
                  f'{pending.data["data"]["id"]}/decision/')
        response = self.fixture.provider_client.post(cancel, {'accepted': False}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        posted = staff.post(execute, {}, format='json')
        self.assertEqual(posted.status_code, 200, posted.data)
        refund = OrderAddonRefund.objects.get(proposal_id=proposal_id)
        self.assertEqual(dict(refund.earning_deductions.values_list('payment_id', 'amount')),
                         {self.payment_id: 1200, other_id: 300})

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '加购退款整单补资与押金缺口保护属正式资金链深水区（18-盘点 加购退款补资/押金扣减待联调）；最终联调启用')
    def test_completed_partial_refund_preserves_remaining_addon_handover(self):
        case = AfterSale.objects.create(order=self.fixture.order, account=self.fixture.boss, reason='加购部分退款')
        staff = staff_client(['order:view', 'order:refund', 'order:settle'])
        staff_refund = f'/api/admin/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        user_refund = f'/api/orders/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        result = staff.post(staff_refund, {'request_id': 'refund-before-handover', 'amount_raw': 100,
                                          'explanation': '部分加购未履行'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        proposal_id = result.data['data']['id']
        for client in (self.fixture.client, self.fixture.provider_client):
            response = client.post(user_refund + f'{proposal_id}/', {'accepted': True}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        refunded = staff.post(staff_refund + f'{proposal_id}/execute/', {}, format='json')
        self.assertEqual(refunded.status_code, 200, refunded.data)
        resolved = staff.post(f'/api/admin/aftersales/{case.pk}/resolve/', {'resolution': '退款完成'}, format='json')
        self.assertEqual(resolved.status_code, 200, resolved.data)
        handover = self.create()
        self.assertEqual((handover['source_basis_before_raw'], handover['retained_basis_raw'],
                          handover['transferred_basis_raw']), (1400, 600, 800))
        self.assertEqual([(item['basis_raw'], item['income_raw']) for item in handover['shares']], [(600, 471), (800, 560)])
        for response in self.agree(handover['id'], [self.fixture.client, self.fixture.provider_client, self.second_client]):
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(OrderAddonHandover.objects.get(pk=handover['id']).status, 'ACCEPTED')

    def test_multiplayer_refund_records_individual_burdens_and_rounding(self):
        handover = self.create()
        for response in self.agree(handover['id'], [self.fixture.client, self.fixture.provider_client, self.second_client]):
            self.assertEqual(response.status_code, 200, response.data)
        AfterSale.objects.create(order=self.fixture.order, account=self.fixture.boss, reason='两人加购售后')
        staff = staff_client(['order:view', 'order:refund', 'order:settle'])
        staff_url = f'/api/admin/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        user_url = f'/api/orders/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        data = {'request_id': 'multiplayer-refund', 'amount_raw': 510, 'explanation': '共同承担',
                'affected_provider_account_ids': [self.fixture.provider.pk, self.second.pk]}
        proposed = staff.post(staff_url, data, format='json')
        self.assertEqual(proposed.status_code, 200, proposed.data)
        proposal_id = proposed.data['data']['id']
        self.assertEqual([row['burden_raw'] for row in proposed.data['data']['participants']], [210, 310])
        private_view = self.second_client.get(user_url + f'{proposal_id}/')
        self.assertEqual(private_view.status_code, 200, private_view.data)
        self.assertEqual([row['account_id'] for row in private_view.data['data']['participants']], [self.second.pk])
        self.assertEqual(private_view.data['data']['provider_burden_raw'], 310)
        for client in (self.fixture.client, self.fixture.provider_client):
            response = client.post(user_url + f'{proposal_id}/', {'accepted': True}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(staff.post(staff_url + f'{proposal_id}/execute/', {}, format='json').status_code, 400)
        self.assertEqual(self.second_client.post(user_url + f'{proposal_id}/', {'accepted': True}, format='json').status_code, 200)
        posted = staff.post(staff_url + f'{proposal_id}/execute/', {}, format='json')
        self.assertEqual(posted.status_code, 200, posted.data)
        from orders.models import OrderAddonRefund
        refund = OrderAddonRefund.objects.get(proposal_id=proposal_id)
        self.assertEqual((refund.amount, refund.addon_pending_deduction, refund.rounding_surplus), (510, 520, 10))
        self.assertEqual(list(refund.earning_deductions.order_by('participant__account_id').values_list(
            'participant__account_id', 'amount')), [(self.fixture.provider.pk, 210), (self.second.pk, 310)])
        from orders.addon_handover import current_responsibilities
        from orders.addon_payment import verify_receipt
        _, shares = current_responsibilities(refund.payment)
        self.assertEqual([(row['basis'], row['income']) for row in shares], [(396, 270), (594, 320)])
        verify_receipt(refund.payment)
        self.assertEqual(staff.post(staff_url + f'{proposal_id}/execute/', {}, format='json').status_code, 200)
        self.assertEqual(OrderAddonRefund.objects.count(), 1)
        again = staff.post(staff_url, {**data, 'request_id': 'multiplayer-refund-next', 'amount_raw': 10}, format='json')
        self.assertEqual(again.status_code, 200, again.data)
        next_id = again.data['data']['id']
        for client in (self.fixture.client, self.fixture.provider_client, self.second_client):
            self.assertEqual(client.post(user_url + f'{next_id}/', {'accepted': True}, format='json').status_code, 200)
        self.assertEqual(staff.post(staff_url + f'{next_id}/execute/', {}, format='json').status_code, 200)
        second_refund = OrderAddonRefund.objects.get(proposal_id=next_id)
        self.assertEqual((second_refund.amount, second_refund.rounding_surplus), (10, 10))
        _, shares = current_responsibilities(refund.payment)
        self.assertEqual([(row['basis'], row['income']) for row in shares], [(392, 260), (588, 310)])
        verify_receipt(refund.payment)

    def test_single_affected_player_does_not_expose_or_change_other_share(self):
        handover = self.create()
        for response in self.agree(handover['id'], [self.fixture.client, self.fixture.provider_client, self.second_client]):
            self.assertEqual(response.status_code, 200, response.data)
        case = AfterSale.objects.create(order=self.fixture.order, account=self.fixture.boss, reason='乙的加购',
                                        affected_provider_account_ids=[self.second.pk])
        staff = staff_client(['order:view', 'order:refund', 'order:settle'])
        staff_url = f'/api/admin/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        user_url = f'/api/orders/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        response = staff.post(staff_url, {'request_id': 'only-second-provider', 'amount_raw': 100,
            'explanation': '只退乙的部分', 'case_id': case.pk,
            'affected_provider_account_ids': [self.second.pk]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        pk = response.data['data']['id']
        self.assertEqual(self.fixture.provider_client.get(user_url + f'{pk}/').status_code, 404)
        for client in (self.fixture.client, self.second_client):
            self.assertEqual(client.post(user_url + f'{pk}/', {'accepted': True}, format='json').status_code, 200)
        self.assertEqual(staff.post(staff_url + f'{pk}/execute/', {}, format='json').status_code, 200)
        from orders.addon_handover import current_responsibilities
        from orders.models import OrderAddonPayment
        _, shares = current_responsibilities(OrderAddonPayment.objects.get(pk=self.payment_id))
        self.assertEqual([(row['basis'], row['income']) for row in shares], [(600, 480), (800, 530)])

    def test_refund_exposes_burden_above_person_remaining_basis(self):
        handover = self.create({**self.body, 'retained_basis_raw': 1})
        for response in self.agree(handover['id'], [self.fixture.client, self.fixture.provider_client, self.second_client]):
            self.assertEqual(response.status_code, 200, response.data)
        AfterSale.objects.create(order=self.fixture.order, account=self.fixture.boss, reason='较小份额取整')
        staff = staff_client(['order:view', 'order:refund'])
        staff_url = f'/api/admin/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        user_url = f'/api/orders/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        proposed = staff.post(staff_url, {'request_id': 'small-share-refund', 'amount_raw': 10,
            'explanation': '共同退款', 'affected_provider_account_ids': [self.fixture.provider.pk, self.second.pk]}, format='json')
        self.assertEqual(proposed.status_code, 200, proposed.data)
        first = proposed.data['data']['participants'][0]
        self.assertEqual((first['basis_raw'], first['burden_raw'], first['excess_burden_raw']), (1, 10, 9))
        self.assertEqual((first['share_plan'][0]['refund_basis'], first['share_plan'][0]['burden']), (0, 1))
        pk = proposed.data['data']['id']
        own = self.fixture.provider_client.get(user_url + f'{pk}/')
        self.assertEqual(own.data['data']['participants'][0]['excess_burden_raw'], 9)
        for client in (self.fixture.client, self.fixture.provider_client, self.second_client):
            self.assertEqual(client.post(user_url + f'{pk}/', {'accepted': True}, format='json').status_code, 200)
        executed = staff.post(staff_url + f'{pk}/execute/', {}, format='json')
        self.assertEqual(executed.status_code, 200, executed.data)
        self.assertEqual(executed.data['data']['participants'][0]['excess_burden_raw'], 9)
        for client, account in ((self.fixture.provider_client, self.fixture.provider),
                                (self.second_client, self.second)):
            visible = client.get(user_url + f'{pk}/')
            self.assertEqual(visible.status_code, 200, visible.data)
            participants = visible.data['data']['participants']
            self.assertEqual([row['account_id'] for row in participants], [account.pk])
            own = participants[0]
            self.assertEqual(own['burden_raw'], own['addon_pending_deduction_raw']
                             + own['main_pending_deduction_raw'] + own['wallet_deduction_raw']
                             + own['deposit_deduction_raw'])

    def test_repeated_small_refunds_do_not_reuse_original_burden_capacity(self):
        handover = self.create({**self.body, 'retained_basis_raw': 10})
        for response in self.agree(handover['id'], [self.fixture.client, self.fixture.provider_client, self.second_client]):
            self.assertEqual(response.status_code, 200, response.data)
        AfterSale.objects.create(order=self.fixture.order, account=self.fixture.boss, reason='两次小额退款')
        staff = staff_client(['order:view', 'order:refund'])
        staff_url = f'/api/admin/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        user_url = f'/api/orders/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        for index in range(2):
            response = staff.post(staff_url, {'request_id': f'small-repeat-{index}', 'amount_raw': 10,
                'explanation': '共同退款', 'affected_provider_account_ids': [self.fixture.provider.pk, self.second.pk]}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            first = response.data['data']['participants'][0]
            segment = first['share_plan'][0]
            self.assertEqual((segment['refund_basis'], segment['burden_capacity'], segment['burden'],
                              first['excess_burden_raw']), (0, 10, 10, 0) if index == 0 else (0, 0, 0, 10))
            pk = response.data['data']['id']
            for client in (self.fixture.client, self.fixture.provider_client, self.second_client):
                self.assertEqual(client.post(user_url + f'{pk}/', {'accepted': True}, format='json').status_code, 200)
            result = staff.post(staff_url + f'{pk}/execute/', {}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
        from orders.models import OrderAddonRefund
        rows = list(OrderAddonRefund.objects.order_by('pk'))
        self.assertEqual(sum(row.rounding_surplus for row in rows), 20)
        self.assertEqual(sum(row.proposal.participants.get(account=self.fixture.provider).excess_burden for row in rows), 10)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '加购退款整单补资与押金缺口保护属正式资金链深水区（18-盘点 加购退款补资/押金扣减待联调）；最终联调启用')
    def test_multiplayer_wallet_and_deposit_are_atomic_and_auditable(self):
        handover = self.create()
        for response in self.agree(handover['id'], [self.fixture.client, self.fixture.provider_client, self.second_client]):
            self.assertEqual(response.status_code, 200, response.data)
        first_user = self.fixture.provider_user
        second_user = OrderProvider.objects.get(order=self.fixture.order, provider_account=self.second).provider
        profiles = [first_user.escort_profile, second_user.escort_profile]
        wallets = []
        registrar = staff_client(['escort:view', 'escort:deposit_topup'])
        for index, (profile, account, user, wallet_balance, deposit) in enumerate(zip(profiles,
                (self.fixture.provider, self.second), (first_user, second_user), (70, 120), (50, 140))):
            profile.deposit_mode, profile.deposit_paid = 'CASH', 0
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            wallet = get_wallet(account=account, user=user)
            wallet.balance = wallet_balance
            wallet.save(update_fields=['balance'])
            wallets.append(wallet)
            response = registrar.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                'amount': deposit, 'reason': '线下核验', 'reference': f'multi-deposit-{index}',
                'client_request_id': f'multi-deposit-{index}'}, format='multipart')
            self.assertEqual(response.status_code, 200, response.data)
        self.fixture.order.providers.update(settled_at=timezone.now())
        AfterSale.objects.create(order=self.fixture.order, account=self.fixture.boss, reason='双人完整退款')
        staff = staff_client(['order:view', 'order:refund', 'order:settle'])
        staff_url = f'/api/admin/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        user_url = f'/api/orders/orders/{self.fixture.order.pk}/addons/payments/{self.payment_id}/refund-proposals/'
        proposal = staff.post(staff_url, {'request_id': 'multi-deposit', 'amount_raw': 1500,
            'explanation': '全部退款', 'affected_provider_account_ids': [self.fixture.provider.pk, self.second.pk]}, format='json')
        self.assertEqual(proposal.status_code, 200, proposal.data)
        pk = proposal.data['data']['id']
        for client in (self.fixture.client, self.fixture.provider_client, self.second_client):
            response = client.post(user_url + f'{pk}/', {'accepted': True}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        execute = staff_url + f'{pk}/execute/'
        self.assertEqual(staff.post(execute, {}, format='json').status_code, 400)
        for wallet, expected in zip(wallets, (70, 120)):
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, expected)
        from orders.models import OrderAddonRefund
        self.assertFalse(OrderAddonRefund.objects.exists())
        topup = registrar.post(f'/api/admin/escorts/{profiles[1].pk}/deposit-topups/', {
            'amount': 10, 'reason': '补足剩余押金', 'reference': 'multi-extra',
            'client_request_id': 'multi-extra'}, format='multipart')
        self.assertEqual(topup.status_code, 200, topup.data)
        result = staff.post(execute, {}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        refund = OrderAddonRefund.objects.get()
        people = list(refund.proposal.participants.order_by('account_id'))
        self.assertEqual([(person.addon_pending_deduction, person.wallet_deduction, person.deposit_deduction)
                          for person in people], [(480, 70, 50), (630, 120, 150)])
        self.assertEqual(list(refund.deposit_deficits.order_by('account_id').values_list('amount', flat=True)), [50, 150])
        for client, person in zip((self.fixture.provider_client, self.second_client), people):
            history = client.get('/api/wallet/transactions/')
            self.assertEqual(history.status_code, 200, history.data)
            entry = next(row for row in history.data['data']['transactions'] if row['id'] == person.provider_transaction_id)
            self.assertEqual((entry['order_id'], entry['addon']['refund_id']), (self.fixture.order.pk, refund.pk))
        finance = staff_client(['transaction:view'])
        listing = finance.get('/api/admin/transactions/', {'order_no_exact': self.fixture.order.order_no})
        self.assertEqual(listing.status_code, 200, listing.data)
        transaction_ids = {item['id'] for item in listing.data['data']['list']}
        self.assertTrue({person.provider_transaction_id for person in people} <= transaction_ids)
        from orders.addon_payment import verify_receipt
        verify_receipt(refund.payment)
        for wallet in wallets:
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 0)
