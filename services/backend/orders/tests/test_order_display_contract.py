from datetime import timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from console.serializers import AdminProviderReportSerializer
from orders.serializers import OrderSerializer
from wallet.models import ProviderReport


class QuantitySerializer(OrderSerializer):
    class Meta(OrderSerializer.Meta):
        fields = ['quantity_unit']


class OrderDiscountSerializer(OrderSerializer):
    class Meta(OrderSerializer.Meta):
        fields = ['original_amount', 'boss_discount', 'promo_discount', 'coupon_discount']


class ReportTimeSerializer(AdminProviderReportSerializer):
    class Meta(AdminProviderReportSerializer.Meta):
        fields = ['created_at', 'submitted_at']


class OrderDisplayContractTest(SimpleTestCase):
    def test_order_discount_amounts_require_the_buyer_or_authorized_staff_delivery(self):
        from orders.models import Order

        order = Order(customer_account_id=7, original_amount=1000, boss_discount=100,
                      promo_discount=0, coupon_discount=100)
        details = {'original_amount': 1000, 'boss_discount': 100, 'promo_discount': 0, 'coupon_discount': 100}
        for account in (None, SimpleNamespace(pk=7, account_type='PROVIDER'),
                        SimpleNamespace(pk=8, account_type='BOSS')):
            context = {'request': SimpleNamespace(account=account)}
            self.assertEqual(OrderDiscountSerializer(order, context=context).data, {'original_amount': 1000})
        buyer = SimpleNamespace(account=SimpleNamespace(pk=7, account_type='BOSS'))
        self.assertEqual(OrderDiscountSerializer(order, context={'request': buyer}).data, details)
        self.assertEqual(OrderDiscountSerializer(order, context={'_staff_order_view': True}).data, details)

    def test_quantity_unit_uses_sale_snapshot_after_catalog_change(self):
        order = SimpleNamespace(
            gameplay_snapshot={'price_unit': '小时'},
            service=SimpleNamespace(price_unit='局'),
        )
        self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '小时')
        order.service.price_unit = '次'
        self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '小时')
        self.assertIn('quantity_unit', OrderSerializer().fields)
        self.assertTrue(OrderSerializer().fields['quantity_unit'].read_only)

    def test_old_or_invalid_unit_does_not_infer_current_catalog_unit(self):
        for snapshot in ({}, {'price_unit': ''}, {'price_unit': '   '}, {'price_unit': 3}, None, []):
            with self.subTest(snapshot=snapshot):
                order = SimpleNamespace(
                    gameplay_snapshot=snapshot,
                    service=SimpleNamespace(price_unit='小时'),
                )
                self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '份')
        order = SimpleNamespace(gameplay_snapshot={'price_unit': ' 局 '})
        self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '局')

    def test_quantity_unit_falls_back_to_order_row_when_gameplay_snapshot_empty(self):
        for snapshot in ({}, None, []):
            with self.subTest(snapshot=snapshot):
                order = SimpleNamespace(
                    gameplay_snapshot=snapshot,
                    price_unit_snapshot='局',
                    service=SimpleNamespace(price_unit='小时'),
                )
                self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '局')
                order.service.price_unit = '次'
                self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '局')
        order = SimpleNamespace(gameplay_snapshot={}, service=SimpleNamespace(price_unit='局'))
        self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '份')

    def test_gameplay_unit_is_not_overridden_by_row_or_catalog_units(self):
        order = SimpleNamespace(
            gameplay_snapshot={'price_unit': '小时'},
            price_unit_snapshot='局',
            service=SimpleNamespace(price_unit='局'),
        )
        self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '小时')
        order.price_unit_snapshot = '次'
        order.service.price_unit = '杯'
        self.assertEqual(QuantitySerializer(order).data['quantity_unit'], '小时')

    def test_report_submission_time_is_distinct_from_creation_time(self):
        created = timezone.now() - timedelta(hours=3)
        submitted = timezone.now() - timedelta(minutes=5)
        report = ProviderReport(created_at=created, submitted_at=submitted)
        row = ReportTimeSerializer(report).data
        self.assertEqual(parse_datetime(row['created_at']), created)
        self.assertEqual(parse_datetime(row['submitted_at']), submitted)
        self.assertNotEqual(row['created_at'], row['submitted_at'])
        self.assertIn('submitted_at', AdminProviderReportSerializer().fields)
        self.assertTrue(AdminProviderReportSerializer().fields['submitted_at'].read_only)

    def test_draft_and_legacy_missing_submission_time_remain_null(self):
        for status in ('DRAFT', 'PENDING', 'APPROVED', 'REJECTED'):
            with self.subTest(status=status):
                report = ProviderReport(status=status, created_at=timezone.now(), submitted_at=None)
                row = ReportTimeSerializer(report).data
                self.assertIsNone(row['submitted_at'])
                self.assertTrue(row['created_at'])

    def test_report_exposes_order_public_number_and_preserves_legacy_lookup(self):
        from unittest.mock import patch
        from orders.models import Order
        from wallet.serializers import ReportSerializer

        class OrderNumberSerializer(AdminProviderReportSerializer):
            class Meta(AdminProviderReportSerializer.Meta):
                fields = ['order_no', 'order_entity_no']

        class ProviderOrderNumberSerializer(ReportSerializer):
            class Meta(ReportSerializer.Meta):
                fields = ['order_no', 'order_entity_no']

        report = ProviderReport(order=Order(id=42, order_no='ORD-LEGACY-42'))
        with patch('identifiers.services.get_entity_number', return_value='SLABCDEFG123'):
            self.assertEqual(OrderNumberSerializer(report).data, {
                'order_no': 'ORD-LEGACY-42', 'order_entity_no': 'SLABCDEFG123',
            })
            self.assertEqual(ProviderOrderNumberSerializer(report).data['order_entity_no'], 'SLABCDEFG123')
