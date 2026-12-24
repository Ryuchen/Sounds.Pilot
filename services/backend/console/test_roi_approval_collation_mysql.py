"""MySQL 回归：审批子查询 object_id 与 CAST(order_id) 文本比较不得混用排序规则。"""
from datetime import timedelta
from unittest import skipUnless

from django.conf import settings
from django.db import connection, connections
from django.test import TestCase
from django.utils import timezone

from console.models import AdminAuditLog
from console.roi_period import unverified_points_waiver_arrivals
from stores.context import store_context
from stores.tests_hosts import xinan_store


@skipUnless(connection.vendor == 'mysql', '仅在 MySQL 上验证排序规则混用')
class RoiApprovalCollationTests(TestCase):
    databases = {'default', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def test_session_mismatched_collation_returns_empty(self):
        if settings.ISOLATED_CONTROL_PLANE:
            self.enterContext(store_context(xinan_store()))
        audit_db = AdminAuditLog.objects.all().db
        conn = connections[audit_db]
        meta = AdminAuditLog._meta
        with conn.cursor() as cursor:
            cursor.execute('SELECT @@collation_connection')
            original_collation = cursor.fetchone()[0]
            cursor.execute(
                'SELECT COLLATION_NAME FROM information_schema.COLUMNS '
                'WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s',
                [meta.db_table, meta.get_field('object_id').column],
            )
            row = cursor.fetchone()
        self.assertIsNotNone(row)
        column_collation = row[0]
        session_collation = 'utf8mb4_general_ci' if column_collation == 'utf8mb4_unicode_ci' else 'utf8mb4_unicode_ci'
        now = timezone.now()
        start = now - timedelta(days=1)
        end = now + timedelta(days=1)
        try:
            with conn.cursor() as cursor:
                cursor.execute('SET SESSION collation_connection = %s', [session_collation])
            self.assertEqual(unverified_points_waiver_arrivals(start, end), set())
        finally:
            with conn.cursor() as cursor:
                cursor.execute('SET SESSION collation_connection = %s', [original_collation])
