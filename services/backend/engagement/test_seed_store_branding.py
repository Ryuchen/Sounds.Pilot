"""运营目录种子命令只写当前门店，不把声浪或兴安的文案写进别家门店。"""
import io
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings

from engagement.models import BroadcastRule, LotteryCampaign
from engagement.services import default_broadcast_template
from stores.context import current_store, store_context
from stores.tests_hosts import xinan_store


@override_settings(DATABASES={
    'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'},
    'store_b': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'},
}, STORE_DATABASE_ALIASES=('store_b',))
class SeedClubEngagementBrandingTests(TestCase):
    databases = {'default', 'store_b'}

    def seed(self):
        # 这条命令平时只允许在 pilot_verify 库执行；用例验证的是写入到哪家门店，
        # 所以只在确认是隔离测试库后放行这一次。
        with patch('orders.management.commands.seed_club_catalog.validate_import_database'):
            call_command('seed_club_engagement', apply=True, stdout=io.StringIO())

    def test_seed_in_a_store_database_uses_that_store_name(self):
        store = xinan_store()
        with store_context(store):
            self.seed()
            self.assertTrue(LotteryCampaign.objects.filter(name='兴安电竞幸运转盘').exists())
            self.assertFalse(LotteryCampaign.objects.filter(name='声浪幸运转盘').exists())
            birthday = BroadcastRule.objects.get(kind='BIRTHDAY').template
            self.assertIn('兴安电竞', birthday)
            self.assertNotIn('声浪', birthday)

    def test_default_database_fallback_uses_the_store_row_instead_of_a_hardcoded_name(self):
        # 没有门店上下文的初始化脚本会被当成声浪店，声浪店没有单独配置的名字，
        # 播报模板就不能再写死「声浪电竞」，而应取目录里的门店名。
        with store_context(None):
            self.assertIsNone(current_store())
            template = default_broadcast_template('BIRTHDAY')
        self.assertIn('声浪电竞', template)
        self.assertFalse(BroadcastRule.objects.exists())
