"""Unit tests for site_messages.delivery shared delivery engine."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.db import DatabaseError
from django.test import TestCase

from club_accounts.models import ClubAccount
from orders.tests.factories import make_order, make_user
from stores.db import transaction

from .delivery import (
    DeliveryDecision,
    account_matches_cycle,
    deliver_delivery_record,
    deliver_intent,
    deliver_intent_batch,
    record_intent,
    refresh_sent_messages,
    require_atomic,
)
from .models import Message, OrderCompletionNotice, OrderTimeoutNotice, ReportApprovalNotice
from wallet.models import ProviderReport


class DeliveryHelpersUnitTest(TestCase):
    def setUp(self):
        self.user = make_user()
        self.account = ClubAccount.objects.create_account(
            username='delivery-boss',
            account_type='BOSS',
        )
        self.order = make_order(self.user, customer_account=self.account, business_cycle=self.account.business_cycle)

    def test_notice_schedule_matches_registered_recovery_tasks(self):
        from config.settings import CELERY_BEAT_SCHEDULE
        from . import tasks

        scheduled = {name: item for name, item in CELERY_BEAT_SCHEDULE.items()
                     if item['task'].startswith('site_messages.tasks.recover_')}
        expected = {name.replace('_', '-'): {'task': task.name, 'schedule': 60.0}
                    for name, task in vars(tasks).items() if name.startswith('recover_')}
        self.assertEqual(scheduled, expected)

    def test_timeout_recovery_counts_attempts_and_continues_after_error(self):
        from .tasks import recover_order_timeout_notices

        first = OrderTimeoutNotice.objects.create(order=self.order)
        second = OrderTimeoutNotice.objects.create(order=make_order(self.user))
        with patch('site_messages.order_timeout_notice.deliver', side_effect=[DatabaseError(), None]) as deliver:
            with self.settings(ORDER_TIMEOUT_NOTICE_RECOVERY_ENABLED=False):
                self.assertEqual(recover_order_timeout_notices.run(), 0)
                deliver.assert_not_called()
            with self.settings(ORDER_TIMEOUT_NOTICE_RECOVERY_ENABLED=True), self.assertLogs('site_messages.tasks') as log:
                self.assertEqual(recover_order_timeout_notices.run(), 2)
            self.assertEqual([c.args for c in deliver.call_args_list], [(first.pk,), (second.pk,)])
            self.assertIn(f'intent={first.pk}', log.output[0])

    def test_account_matches_cycle_validates_type_bool_and_login(self):
        cycle = self.account.business_cycle
        self.assertTrue(account_matches_cycle(self.account, cycle, account_type='BOSS'))
        self.assertFalse(account_matches_cycle(self.account, True, account_type='BOSS'))
        self.assertFalse(account_matches_cycle(self.account, 0, account_type='BOSS'))
        self.assertFalse(account_matches_cycle(self.account, cycle, account_type='PROVIDER'))
        self.assertTrue(account_matches_cycle(self.account, cycle, account_types=('BOSS', 'PROVIDER')))

        self.account.can_login = False
        self.assertTrue(account_matches_cycle(self.account, cycle, account_type='BOSS'))
        self.assertFalse(account_matches_cycle(self.account, cycle, account_type='BOSS', require_login=True))

    def test_require_atomic_and_record_intent_mismatch(self):
        with patch.object(transaction.get_connection(), 'in_atomic_block', False):
            with self.assertRaisesMessage(RuntimeError, 'atomic required'):
                require_atomic('atomic required')
        with transaction.atomic():
            require_atomic('atomic required')
            intent, created = record_intent(
                OrderTimeoutNotice,
                lookup={'order': self.order},
                defaults={'account_id': self.account.pk, 'business_cycle': self.account.business_cycle,
                          'legacy_user_id': self.user.pk, 'refunded_to_wallet': False,
                          'refunded_points': False, 'preview': '初始摘要'},
                mismatch_error='来源不一致',
            )
            self.assertTrue(created)
            same, created_again = record_intent(
                OrderTimeoutNotice,
                lookup={'order': self.order},
                defaults={'account_id': self.account.pk, 'business_cycle': self.account.business_cycle,
                          'legacy_user_id': self.user.pk, 'refunded_to_wallet': False,
                          'refunded_points': False, 'preview': '初始摘要'},
                mismatch_error='来源不一致',
            )
            self.assertFalse(created_again)
            self.assertEqual(same.pk, intent.pk)
            with self.assertRaisesMessage(ValueError, '来源不一致'):
                record_intent(
                    OrderTimeoutNotice,
                    lookup={'order': self.order},
                    defaults={'account_id': self.account.pk, 'business_cycle': self.account.business_cycle,
                              'legacy_user_id': self.user.pk, 'refunded_to_wallet': True,
                              'refunded_points': False, 'preview': '变化摘要'},
                    mismatch_error='来源不一致',
                )

    def test_deliver_intent_happy_path_and_idempotent_replay(self):
        intent = OrderTimeoutNotice.objects.create(
            order=self.order,
            account_id=self.account.pk,
            business_cycle=self.account.business_cycle,
            legacy_user_id=self.user.pk,
            preview='超时取消',
        )
        notifier = MagicMock()

        def lock_targets(_initial):
            return OrderTimeoutNotice.objects.select_for_update().get(pk=intent.pk), self.account

        def evaluate(locked_intent, account):
            return DeliveryDecision.send(
                account=account,
                business_cycle=locked_intent.business_cycle,
                msg_type='ORDER',
                recipient_id=locked_intent.legacy_user_id,
                title='订单超时已取消',
                preview=locked_intent.preview,
                related_order_id=self.order.pk,
            )

        first = deliver_intent(
            intent.pk,
            model=OrderTimeoutNotice,
            initial_fields=('account_id',),
            lock_targets=lock_targets,
            evaluate=evaluate,
            notifier=notifier,
        )
        self.assertIsNotNone(first)
        intent.refresh_from_db()
        self.assertIsNotNone(intent.completed_at)
        self.assertIsNotNone(intent.message_id)
        self.assertEqual(Message.objects.count(), 1)
        notifier.assert_called_once_with(self.account.pk, business_cycle=self.account.business_cycle)

        # Replay must be an idempotent no-op.
        second = deliver_intent(
            intent.pk,
            model=OrderTimeoutNotice,
            initial_fields=('account_id',),
            lock_targets=lock_targets,
            evaluate=evaluate,
            notifier=notifier,
        )
        self.assertIsNone(second)
        self.assertEqual(Message.objects.count(), 1)
        notifier.assert_called_once()

    def test_deliver_intent_status_tracked_review_skip_defer_and_db_error_recovery(self):
        provider_user = make_user(username='delivery-provider-user')
        provider = ClubAccount.objects.create_account(
            username='delivery-provider',
            account_type='PROVIDER',
        )
        report = ProviderReport.objects.create(
            provider=provider_user,
            provider_account=provider,
            order=self.order,
            amount=100,
        )
        notice = ReportApprovalNotice.objects.create(
            report=report,
            account_id=provider.pk,
            business_cycle=provider.business_cycle,
            audited_at=self.order.created_at,
            kind='APPROVED',
            preview='报单已通过',
        )

        def lock_targets(_initial):
            return ReportApprovalNotice.objects.select_for_update().get(pk=notice.pk), provider

        # Defer keeps PENDING with no completed_at.
        res = deliver_intent(
            notice.pk,
            model=ReportApprovalNotice,
            initial_fields=('account_id',),
            lock_targets=lock_targets,
            evaluate=lambda _n, _a: DeliveryDecision.defer(),
            status_tracked=True,
        )
        self.assertIsNone(res)
        notice.refresh_from_db()
        self.assertEqual(notice.status, 'PENDING')
        self.assertIsNone(notice.completed_at)

        # DatabaseError rolls back atomically so retry can recover.
        with patch('site_messages.models.Message.objects.create', side_effect=DatabaseError('boom')):
            with self.assertRaises(DatabaseError):
                deliver_intent(
                    notice.pk,
                    model=ReportApprovalNotice,
                    initial_fields=('account_id',),
                    lock_targets=lock_targets,
                    evaluate=lambda n, a: DeliveryDecision.send(
                        account=a,
                        business_cycle=n.business_cycle,
                        title='报单审核通过',
                        preview=n.preview,
                        assignment_alert=False,
                    ),
                    status_tracked=True,
                )
        notice.refresh_from_db()
        self.assertEqual(notice.status, 'PENDING')
        self.assertIsNone(notice.message_id)
        self.assertFalse(Message.objects.exists())

        # Retry transitions cleanly to REVIEW (and SKIPPED on another instance).
        deliver_intent(
            notice.pk,
            model=ReportApprovalNotice,
            initial_fields=('account_id',),
            lock_targets=lock_targets,
            evaluate=lambda _n, _a: DeliveryDecision.review('原周期待核对'),
            status_tracked=True,
        )
        notice.refresh_from_db()
        self.assertEqual((notice.status, notice.note), ('REVIEW', '原周期待核对'))
        self.assertIsNotNone(notice.completed_at)

        # Refresh sent messages helper.
        sent_msg = Message.objects.create(
            recipient_account=provider,
            recipient_business_cycle=provider.business_cycle,
            title='旧标题',
            preview='旧摘要',
        )
        notice2 = ReportApprovalNotice.objects.create(
            report=report,
            account_id=provider.pk,
            business_cycle=provider.business_cycle,
            audited_at=self.order.created_at + timedelta(seconds=1),
            kind='REJECTED',
            preview='old',
            status='SENT',
            message=sent_msg,
        )
        notifier = MagicMock()
        with transaction.atomic():
            refresh_sent_messages(
                ReportApprovalNotice.objects.filter(pk=notice2.pk),
                lambda _row: ('新标题', '新摘要'),
                atomic_error='需同事务',
                notifier=notifier,
            )
        sent_msg.refresh_from_db()
        self.assertEqual((sent_msg.title, sent_msg.preview), ('新标题', '新摘要'))
        notifier.assert_called_once_with(provider.pk, business_cycle=provider.business_cycle)

    def test_deliver_delivery_record_and_batch_error_handling(self):
        fake_logger = MagicMock()
        result = deliver_delivery_record(
            lock_and_get_or_create=lambda: (_ for _ in ()).throw(DatabaseError('transient')),
            evaluate=lambda _ctx: DeliveryDecision.skip('unused'),
            logger=fake_logger,
            error_message='delivery failed id=%s',
            error_args=(42,),
        )
        self.assertIsNone(result)
        fake_logger.exception.assert_called_once_with('delivery failed id=%s', 42)

        processed = []
        finalized = []

        def deliver_item(position, intent):
            if position == 0:
                raise RuntimeError('first item broken')
            processed.append((position, intent))

        deliver_intent_batch(
            intents=['a', 'b'],
            deliver_item=deliver_item,
            finalize_batch=lambda: finalized.append(True),
            logger=fake_logger,
            item_error_message='item %s failed',
            item_error_args=lambda pos, _item: (pos,),
            batch_error_message='batch failed %s',
            batch_error_args=(99,),
        )
        self.assertEqual(processed, [(1, 'b')])
        self.assertEqual(finalized, [True])

    def test_non_status_intent_rejects_review_decision(self):
        from orders.models import OrderStatusLog
        log = OrderStatusLog.objects.create(order=self.order, from_status='IN_SERVICE', to_status='COMPLETED', action='COMPLETE')
        intent = OrderCompletionNotice.objects.create(
            status_log=log,
            account_id=self.account.pk,
            business_cycle=self.account.business_cycle,
            legacy_user_id=self.user.pk,
            title='完成',
            preview='完成',
        )
        with self.assertRaises(ValueError):
            deliver_intent(
                intent.pk,
                model=OrderCompletionNotice,
                initial_fields=('account_id',),
                lock_targets=lambda _i: (OrderCompletionNotice.objects.select_for_update().get(pk=intent.pk), SimpleNamespace()),
                evaluate=lambda _n, _c: DeliveryDecision.review('invalid'),
                status_tracked=False,
            )
