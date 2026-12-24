"""Real points agreement and payroll barrier against an isolated MySQL server."""
import os
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless

from django.conf import settings
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.payroll_event_barrier import lock_payroll_events
from console.payroll_models import PayrollEventBarrier
from engagement.models import PointLedger
from orders.models import NegotiationProposal, Order, OrderProvider, OrderRefund
from orders.points_checkout import require_isolated_checkout
from orders.tests.factories import make_console_user
from orders.tests import test_points_checkout_integration as checkout_fixture
from orders.tests.test_release_flow import screenshot
from stores.context import store_context
from stores.db import transaction
from wallet.models import Transaction


@skipUnless('store_b' in settings.DATABASES and
            os.environ.get('DJANGO_SETTINGS_MODULE') == 'config.ordinary_followup_mysql_test_settings',
            'Requires the dedicated isolated two-store MySQL runner')
@override_settings(ALLOWED_HOSTS=['*'], PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    POINTS_REDEMPTION_PREVIEW_ENABLED=True, DISCOUNT_OPTIONS_PREVIEW_ENABLED=True,
    DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True, POINTS_USAGE_SWITCHES_ENABLED=True,
    SERVICE_ORDER_POINTS_RECEIPT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
    SERVICE_POINTS_CHECKOUT_TESTING=True, SERVICE_POINTS_ASSIGN_TESTING=True, SERVICE_POINTS_REPORT_TESTING=True,
    SERVICE_POINTS_FUNDING_TESTING=True, SERVICE_POINTS_SETTLEMENT_TESTING=True,
    SERVICE_POINTS_NEGOTIATION_TESTING=True, SERVICE_POINTS_NEGOTIATION_AGREEMENT_TESTING=True,
    SERVICE_POINTS_NEGOTIATION_EXECUTION_TESTING=True, SERVICE_POINTS_NEGOTIATION_POSTING_TESTING=True,
    SERVICE_POINTS_NEGOTIATION_TERMINATION_TESTING=True, SERVICE_POINTS_FUNDING_RELEASE_TESTING=True,
    REFUND_DEPOSIT_DEFICIT_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    REQUIRE_ORDER_EVIDENCE_IMAGES=True, NEGOTIATION_PROPOSAL_ENABLED=True,
    NEGOTIATION_REFUND_EXECUTION_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
    LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False,
    CELERY_TASK_ALWAYS_EAGER=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class PointsPayrollBarrierMySQLTest(TransactionTestCase):
    databases = {'default', 'store_b'} if 'store_b' in settings.DATABASES else {'default'}
    setUp = checkout_fixture.PointsFundingPlatformRecoveryTests.setUp
    payload = checkout_fixture.PointsFundingPlatformRecoveryTests.payload
    quoted_payload = checkout_fixture.PointsFundingPlatformRecoveryTests.quoted_payload
    verify = checkout_fixture.PointsFundingPlatformRecoveryTests.verify
    fund = checkout_fixture.PointsFundingPlatformRecoveryTests.fund

    def create_assigned_points_order(self):
        # TransactionTestCase 会清掉迁移初始化的本店互斥行。
        PayrollEventBarrier.objects.get_or_create(pk=1)
        return checkout_fixture.PointsFundingPlatformRecoveryTests.create_assigned_points_order(self)

    def test_agreed_points_refund_waits_before_order_lock_and_posts_once(self):
        with TemporaryDirectory(prefix='pilot-points-gate-') as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            require_isolated_checkout()
            order = Order.objects.get(pk=self.order.pk)
            assignment = OrderProvider.objects.get(order=order)
            player = APIClient(HTTP_HOST='xa.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(assignment.provider_account)[0])
            boss = APIClient(HTTP_HOST='xa.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(order.customer_account)[0])
            started = player.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image':screenshot()}, format='multipart')
            self.assertEqual(started.data['code'], 0, started.data)
            admin = make_console_user(['order:view', 'support:edit', 'order:refund', 'order:settle'])
            staff = get_or_create_account_for_legacy_user(admin)
            admin.admin_membership.account = staff
            admin.admin_membership.save(update_fields=['account'])
            client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff)[0])
            opened = client.post('/api/admin/aftersales/open-negotiation/', {'order_id':order.pk,
                'reason':'积分协商退款', 'affected_provider_account_ids':[assignment.provider_account_id],
                'client_request_id':'points-gate-case'}, format='json')
            self.assertEqual(opened.data['code'], 0, opened.data)
            case_id = opened.data['data']['id']
            proposal_url = f'/api/admin/aftersales/{case_id}/negotiation-proposal/'
            proposal = {
                'expected_version': 0, 'refund_units': 1000, 'explanation': '积分和店币按原构成退回',
            }
            counts = (NegotiationProposal.objects.count(), Transaction.objects.count(), PointLedger.objects.count())
            # Reject the stale equivalent-value deduction without changing any ledger.
            stale = client.post(proposal_url, {**proposal, 'request_id': 'points-gate-stale',
                'provider_terms': [{'account_id': assignment.provider_account_id, 'retained_units': 3800}]},
                format='json')
            self.assertEqual(stale.status_code, 400, stale.data)
            self.assertIn('陪玩承担及保留收益已变化', stale.data['msg'])
            self.assertEqual((NegotiationProposal.objects.count(), Transaction.objects.count(), PointLedger.objects.count()),
                             counts)
            self.assertFalse(OrderRefund.objects.filter(order=order).exists())
            proposed = client.post(proposal_url, {**proposal, 'request_id': 'points-gate-proposal',
                'provider_terms': [{'account_id': assignment.provider_account_id, 'retained_units': 4140}]},
                format='json')
            self.assertEqual(proposed.data['code'], 0, proposed.data)
            proposal_id = proposed.data['data']['id']
            user_url = f'/api/orders/orders/{order.pk}/negotiation-proposal/'
            for actor in (boss, player):
                accepted = actor.post(user_url, {'proposal_id':proposal_id, 'accepted':True}, format='json')
                self.assertEqual(accepted.data['code'], 0, accepted.data)
            order.refresh_from_db()
            accepted_proposal = NegotiationProposal.objects.get(pk=proposal_id)
            self.assertTrue(order.in_service_at and order.service_clock_version is not None
                and order.service_aftersale_hours is not None and order.service_freeze_hours is not None
                and order.service_deposit_percent is not None
                and order.in_service_at <= accepted_proposal.accepted_at <= timezone.now()
                and order.status == Order.Status.IN_SERVICE and order.settlement_mode == Order.SettlementMode.REPORT_APPROVAL, 
                {'in_service_at':order.in_service_at, 'accepted_at':accepted_proposal.accepted_at,
                 'now':timezone.now(), 'clock':order.service_clock_version,
                 'aftersale':order.service_aftersale_hours, 'freeze':order.service_freeze_hours,
                 'deposit':order.service_deposit_percent, 'status':order.status, 'mode':order.settlement_mode})
            url = f'/api/admin/aftersales/{case_id}/negotiation-execution/'
            def payload(request_id):
                return {'proposal_id': proposal_id, 'client_request_id': request_id}

            auth = 'Bearer ' + issue_account_tokens(staff)[0]

            def post(request_id):
                close_old_connections()
                try:
                    with store_context(self.second):
                        session = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=auth)
                        response = session.post(url, payload(request_id), format='json')
                        return request_id, response.status_code, response.data
                finally:
                    close_old_connections()

            request_ids = ('points-gate-post-a', 'points-gate-post-b')
            with ThreadPoolExecutor(max_workers=2) as pool:
                with transaction.atomic():
                    lock_payroll_events()
                    pending = [pool.submit(post, request_id) for request_id in request_ids]
                    deadline, waiting = monotonic() + 10, set()
                    while monotonic() < deadline:
                        with connections['store_b'].cursor() as cursor:
                            cursor.execute('SHOW FULL PROCESSLIST')
                            waiting = {row[0] for row in cursor.fetchall()
                                       if row[3] == connections['store_b'].settings_dict['NAME'] and row[4] == 'Query'
                                       and 'CONSOLE_PAYROLLEVENTBARRIER' in str(row[7] or '').upper()
                                       and 'LOCK IN SHARE MODE' in str(row[7] or '').upper()}
                        if len(waiting) == 2:
                            break
                        done = [attempt.result() for attempt in pending if attempt.done()]
                        if done:
                            self.fail(f'Refund returned before the barrier: {done}')
                        sleep(0.05)
                    self.assertEqual(len(waiting), 2, 'Both refunds must wait on distinct MySQL sessions')
                    Order.objects.select_for_update(nowait=True).get(pk=order.pk)
                    self.assertFalse(OrderRefund.objects.filter(order=order).exists())
                results = [attempt.result(timeout=30) for attempt in pending]

            winners = [(key, data) for key, status, data in results if status == 200 and data.get('code') == 0]
            self.assertEqual(len(winners), 1, results)
            winning_id, posted = winners[0]
            winning = posted['data']
            loser, = [(status, data) for key, status, data in results if key != winning_id]
            self.assertEqual((loser[0], loser[1]['code']), (400, 400), results)
            self.assertIn('该方案已处理，请核对原退款记录', loser[1]['msg'])
            self.assertEqual((winning['refund_coin_units'], winning['refund_points_hundredths'],
                              winning['client_request_id']), (660, 1666, winning_id))
            refund = OrderRefund.objects.get(order=order)
            self.assertEqual((refund.pk, refund.client_request_id), (winning['refund_id'], winning_id))
            replay = client.post(url, payload(winning_id), format='json')
            self.assertEqual((replay.status_code, replay.data['code']), (200, 0), replay.data)
            self.assertEqual((replay.data['data']['execution_id'], replay.data['data']['refund_id']),
                             (winning['execution_id'], refund.pk))
            self.assertEqual(OrderRefund.objects.filter(order=order).count(), 1)
            self.assertEqual(list(Transaction.objects.filter(order=order, tx_type='REFUND', status='SUCCESS')
                                  .values_list('amount', flat=True)), [660])
            self.assertEqual(list(PointLedger.objects.filter(order=order, kind='ORDER_POINTS_RETURN')
                                  .values_list('amount', flat=True)), [1666])
