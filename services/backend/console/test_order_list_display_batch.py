from contextlib import ExitStack

from django.db import connections
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from club_accounts.tokens import issue_account_tokens
from orders.models import Order, OrderProvider, OrderRefund
from orders.segment_financial_capture import prime_transfer_income_pending, transfer_income_pending
from orders.tests import test_release_flow as release_flow


def _fill_defaults(model, overrides):
    values = {}
    for field in model._meta.fields:
        if field.primary_key:
            continue
        if field.name in overrides:
            values[field.name] = overrides[field.name]
        elif field.attname in overrides:
            values[field.attname] = overrides[field.attname]
        elif field.is_relation:
            if not field.null and field.default is None:
                raise ValueError(f'缺少必填关联字段：{field.name}')
        elif field.has_default():
            values[field.name] = field.get_default()
        elif field.null:
            continue
        elif field.get_internal_type() in ('CharField', 'TextField'):
            values[field.name] = ''
        elif field.get_internal_type() == 'BooleanField':
            values[field.name] = False
        elif field.get_internal_type() == 'JSONField':
            values[field.name] = {}
        elif 'Integer' in field.get_internal_type():
            values[field.name] = 0
    return values


@override_settings(
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    REQUIRE_ORDER_EVIDENCE_IMAGES=False,
    REQUIRE_RECHARGE_PROOF=False,
    LEGACY_FORCE_AUTH_COMPAT=False,
)
class AdminOrderListDisplayBatchTest(APITestCase):
    databases = '__all__'
    setUp = release_flow.ReleaseFlowTest.setUp

    def _template_order(self):
        self.ok = release_flow.ReleaseFlowTest.ok.__get__(self)
        self.login = release_flow.ReleaseFlowTest.login.__get__(self)
        self.recharge = release_flow.ReleaseFlowTest.recharge.__get__(self)
        from wallet.services import get_wallet
        get_wallet(account=self.accounts[self.provider.pk], user=self.provider)
        self.ok(self.recharge('batch-r1', 'batch-req-r1'))
        self.login(self.boss)
        data = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'batch-template-order',
        }, format='json'))
        return Order.objects.get(pk=data['id'])

    def _clone_orders(self, template, count, tag):
        base = {field.get_attname(): getattr(template, field.get_attname()) for field in Order._meta.fields}
        base.pop('id', None)
        rows = []
        for i in range(count):
            item = dict(base)
            item['order_no'] = f'SLBT{tag}{i:020d}'[:32]
            if i % 3 == 0:
                item['payment_status'] = 'PARTIALLY_REFUNDED'
                item['status'] = 'COMPLETED'
            rows.append(Order(**item))
        Order.objects.bulk_create(rows, batch_size=500)
        created = list(Order.objects.filter(order_no__startswith=f'SLBT{tag}').order_by('pk'))
        tpl_providers = list(OrderProvider.objects.filter(order=template))
        provider_rows = []
        for order in created:
            for src in tpl_providers:
                values = {f.get_attname(): getattr(src, f.get_attname()) for f in OrderProvider._meta.fields if f.name != 'id'}
                values['order_id'] = order.pk
                provider_rows.append(OrderProvider(**values))
        OrderProvider.objects.bulk_create(provider_rows, batch_size=500)
        return created

    def test_prime_transfer_income_pending_matches_uncached(self):
        from unittest.mock import patch
        from orders.models import OrderSegmentSettlementManifest
        template = self._template_order()
        orders = [template, *self._clone_orders(template, 12, 'E')]
        for index, order in enumerate(orders):
            if index % 4 == 0:
                order.settled_at = timezone.now()
            if index % 5 == 0 and order.payment_status == 'PARTIALLY_REFUNDED':
                OrderRefund.objects.create(**_fill_defaults(OrderRefund, {
                    'order': order, 'amount': 100, 'reason': '批处理一致性夹具',
                }))
        OrderSegmentSettlementManifest.objects.create(**_fill_defaults(OrderSegmentSettlementManifest, {
            'order': orders[2],
        }))

        with patch('orders.segment_settlement.protection_enabled', return_value=True):
            primed_accounts = [None, self.accounts[self.provider.pk].pk]
            all_accounts = [*primed_accounts, self.accounts[self.boss.pk].pk]
            uncached_false = {
                (order.pk, aid): transfer_income_pending(order, aid) for order in orders for aid in all_accounts
            }
            uncached_true = {
                (order.pk, aid): transfer_income_pending(order, aid, display_only=True)
                for order in orders for aid in all_accounts
            }
            cache = {}
            prime_transfer_income_pending(orders, cache)
            for order in orders:
                for aid in primed_accounts:
                    self.assertIn((order.pk, aid, False), cache)
                for aid in all_accounts:
                    self.assertEqual(transfer_income_pending(order, aid, cache=cache), uncached_false[(order.pk, aid)])
                    self.assertEqual(
                        transfer_income_pending(order, aid, display_only=True, cache=cache),
                        uncached_true[(order.pk, aid)],
                    )

    def test_admin_order_list_queries_stay_bounded(self):
        template = self._template_order()
        created = self._clone_orders(template, 24, 'Q')
        for order in created[::3]:
            order.payment_status = 'PARTIALLY_REFUNDED'
            order.save(update_fields=['payment_status'])
            OrderRefund.objects.create(**_fill_defaults(OrderRefund, {
                'order': order, 'amount': 100, 'reason': '列表查询数回归夹具',
            }))

        token, _ = issue_account_tokens(self.accounts[self.admin.pk])
        client = APIClient(HTTP_AUTHORIZATION='Bearer ' + token)
        client.get('/api/admin/orders/?page=1&page_size=20', format='json')

        with ExitStack() as stack:
            caps = [stack.enter_context(CaptureQueriesContext(c)) for c in connections.all()]
            response = client.get('/api/admin/orders/?page=1&page_size=20', format='json')
        sql_count = sum(len(c.captured_queries) for c in caps)

        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data['data']['list']
        self.assertEqual(len(rows), 20)
        self.assertTrue(any(row.get('refund_summary') for row in rows), rows[:1])
        self.assertLess(sql_count, 90, f'后台订单列表每页 SQL 数异常增长：{sql_count}')

    def test_refund_summary_owner_map_and_flat_queries(self):
        from django.test.utils import CaptureQueriesContext
        from club_accounts.models import LegacyAccountMap
        from orders.refunds import refund_summary
        from wallet.models import Wallet
        from wallet.notifier import owner_account_id

        order = self._template_order()
        wallet = Wallet.objects.get(user=self.provider)
        wallet.account_id = None
        wallet.save(update_fields=['account_id'])
        LegacyAccountMap.objects.get_or_create(
            legacy_user_id=wallet.user_id, defaults={'account_id': self.accounts[self.provider.pk].pk}
        )
        self.assertEqual(
            owner_account_id(wallet, account_map={wallet.user_id: self.accounts[self.provider.pk].pk}),
            owner_account_id(wallet),
        )
        self.assertEqual(owner_account_id(wallet, account_map={}), owner_account_id(wallet))
        self.assertIsNone(owner_account_id(wallet, account_map={wallet.user_id: None}))

        OrderRefund.objects.create(**_fill_defaults(OrderRefund, {
            'order': order, 'amount': 50, 'reason': '初始退款夹具', 'client_request_id': 'rs-flat-seed',
        }))
        with ExitStack() as stack:
            caps = [stack.enter_context(CaptureQueriesContext(c)) for c in connections.all()]
            first = refund_summary(order, detailed=True, account=self.accounts[self.admin.pk], shared_cache={})
        sql_one = sum(len(c.captured_queries) for c in caps)

        for i in range(20):
            OrderRefund.objects.create(**_fill_defaults(OrderRefund, {
                'order': order, 'amount': 50, 'reason': '多退款行平稳性夹具',
                'client_request_id': f'rs-flat-{i}',
            }))
        with ExitStack() as stack:
            caps = [stack.enter_context(CaptureQueriesContext(c)) for c in connections.all()]
            more = refund_summary(order, detailed=True, account=self.accounts[self.admin.pk], shared_cache={})
        sql_many = sum(len(c.captured_queries) for c in caps)
        self.assertEqual(len(more['records']), len(first['records']) + 20 if first else 20)
        self.assertLess(sql_many, sql_one + 5, f'退款行数增长导致查询数线性膨胀：{sql_one} -> {sql_many}')
