from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from common.mysql_test_support import require_disposable_mysql
from orders import addon_payment, addon_refund
from orders.aftersale import append_history
from orders.models import AfterSale, OrderAddonRefund
from orders.tests import test_addon_intents
from orders.tests.test_addon_configuration import staff_client
from orders.tests.test_addon_payment import prepare
from stores.context import store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from wallet.models import Transaction, Wallet
from common.test_pk_alignment import align_store_pks_case


@skipUnless('store_b' in settings.DATABASES, 'Requires two isolated store databases')
@override_settings(ADDON_PAYMENT_INTERNAL_TESTING=True, ADDON_REFUND_EXECUTION_INTERNAL_TESTING=True,
                   LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'], CELERY_TASK_ALWAYS_EAGER=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
@align_store_pks_case
class AddonRefundReceiptAccessTests(TransactionTestCase):
    databases = {'default', 'store_b'} if 'store_b' in settings.DATABASES else {'default'}
    if settings.ISOLATED_CONTROL_PLANE:
        databases.add('store_a')
    reset_sequences = True

    @classmethod
    def setUpClass(cls):
        for alias in cls.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        super().setUpClass()

    def executed_receipt(self, store, host, amount):
        with store_context(store):
            fixture = test_addon_intents.AddonIntentTests(
                methodName='test_boss_intent_records_sources_snapshot_and_idempotency_without_payment')
            intent_id, _ = prepare(fixture, host=host)
            fixture.provider_client.defaults['HTTP_HOST'] = host
            profile = fixture.provider_user.escort_profile
            profile.account = fixture.provider
            profile.save(update_fields=['account'])
            payment = addon_payment.pay(intent_id, actor=fixture.boss)
            case = AfterSale.objects.create(order=fixture.order, account=fixture.boss, addon_payment=payment,
                reason='核对原加购', affected_provider_account_ids=[fixture.provider.pk],
                affected_segment_ids=[fixture.segment.pk], client_request_id=f'case-{store.slug}')
            append_history(case)
            case.save(update_fields=['history'])
            staff = staff_client(['order:refund'])
            path = f'orders/{fixture.order.pk}/addons/payments/{payment.pk}/refund-proposals/'
            opened = staff.post(f'/api/admin/{path}', {
                'request_id': 'receipt-access', 'amount_raw': amount, 'explanation': '核对原加购',
                'case_id': case.pk, 'case_request_id': case.client_request_id, 'create_only': True,
                'affected_provider_account_ids': [fixture.provider.pk],
            }, format='json')
            self.assertEqual(opened.status_code, 200, opened.data)
            path += f"{opened.data['data']['id']}/"
            for signer in (fixture.client, fixture.provider_client):
                signed = signer.post(f'/api/orders/{path}', {'accepted': True}, format='json')
                self.assertEqual(signed.status_code, 200, signed.data)
            executed = staff.post(f'/api/admin/{path}execute/', {}, format='json')
            self.assertEqual(executed.status_code, 200, executed.data)
            receipt = executed.data['data']['execution_receipt']
            self.assertEqual(receipt['amount_raw'], amount)
            return f'/api/admin/{path}execution-receipt/', case, receipt

    def ledger(self, store):
        with store_context(store):
            return (
                list(Wallet.objects.order_by('pk').values_list('pk', 'balance')),
                list(Transaction.objects.order_by('pk').values_list('pk', 'wallet_id', 'amount', 'balance_after')),
                list(OrderAddonRefund.objects.order_by('pk').values_list('pk', 'buyer_transaction_id', 'amount')),
            )

    def read_during_role_change(self, reader, path, receipt, editor, change_url, changes):
        verified = Queue()
        resume = Event()
        original = addon_refund._execution_receipt

        def verify_then_wait(*args, **kwargs):
            result = original(*args, **kwargs)
            verified.put(result)
            if not resume.wait(10):
                raise AssertionError('The role update did not finish before resuming the GET')
            return result

        def read():
            try:
                return reader.get(path)
            finally:
                connections.close_all()

        with patch.object(addon_refund, '_execution_receipt', side_effect=verify_then_wait), \
                ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(read)
            try:
                self.assertEqual(verified.get(timeout=10), receipt)
                updated = editor.patch(change_url, changes, format='json')
                self.assertEqual(updated.status_code, 200, updated.data)
                self.assertEqual(updated['X-Store-Slug'], 'shenglang')
                for field, value in changes.items():
                    self.assertEqual(updated.data['data'][field], value)
            finally:
                resume.set()
            return pending.result(timeout=10)

    def test_exact_receipt_rechecks_committed_store_role_changes_before_response(self):
        store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'database_alias': 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default',
            'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
        })
        other_store = xinan_store()
        path, case, receipt = self.executed_receipt(store, 'sl.esports.club', 500)
        other_path, other_case, other_receipt = self.executed_receipt(other_store, 'xa.esports.club', 600)
        self.assertEqual((path, case.pk), (other_path, other_case.pk))
        permissions = ['order:view', 'order:refund', 'support:view']
        with store_context(store):
            reader = staff_client(permissions)
            editor = staff_client(['role:edit', 'admin:edit'])
        with store_context(other_store):
            other_reader = staff_client(['order:view'])
        before = (self.ledger(store), self.ledger(other_store))
        shown = reader.get(path)
        self.assertEqual(shown.status_code, 200, shown.data)
        self.assertEqual(shown['X-Store-Slug'], store.slug)
        self.assertEqual(shown.data['data']['execution_receipt'], receipt)
        self.assertEqual(shown.data['data']['case_request_id'], case.client_request_id)
        with store_context(store):
            membership = shown.wsgi_request.account.admin_membership
            role = membership.roles.get()
            self.assertTrue(membership.is_active)
            self.assertEqual(role.permissions, permissions)

        role_url = f'/api/admin/roles/{role.pk}/'
        membership_url = f'/api/admin/admins/{membership.pk}/'
        transitions = (
            (role_url, {'permissions': ['service:view']}, 403),
            (membership_url, {'is_active': False}, 401),
        )
        for url, changes, next_status in transitions:
            with self.subTest(changes=changes):
                denied = self.read_during_role_change(reader, path, receipt, editor, url, changes)
                self.assertEqual(denied.status_code, 403, denied.data)
                self.assertEqual(denied.json(), {'code': 403, 'msg': '无权查看加购退款凭证'})
                next_read = reader.get(path)
                next_body = next_read.json()
                self.assertEqual(next_read.status_code, next_status, next_body)
                self.assertNotIn('data', next_body)
                other = other_reader.get(path)
                self.assertEqual(other.status_code, 200, other.data)
                self.assertEqual(other['X-Store-Slug'], other_store.slug)
                self.assertEqual(other.data['data']['case_request_id'], other_case.client_request_id)
                self.assertEqual(other.data['data']['execution_receipt'], other_receipt)
                self.assertEqual((self.ledger(store), self.ledger(other_store)), before)
            if url == role_url:
                restored = editor.patch(role_url, {'permissions': permissions}, format='json')
                self.assertEqual(restored.status_code, 200, restored.data)
                self.assertEqual(restored.data['data']['permissions'], permissions)
