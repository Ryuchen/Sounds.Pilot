from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.test import TestCase

from console.models import AdminRole
from stores.license_features import tier_features
from stores.models import LicenseTierFeatureOverride, PlatformAccount


class DeadCleanupMigrationTests(TestCase):
    def test_payment_fee_role_permissions_are_removed_without_touching_other_codes(self):
        role = AdminRole.objects.create(
            code='cleanup_dead_fee_role', name='清理测试角色',
            permissions=['role:edit', 'payment_fee:view', 'payment_fee:edit'],
        )
        module = import_module('console.migrations.0045_remove_payment_fee_role_permissions')
        module.remove_payment_fee_permissions(apps, SimpleNamespace(connection=connection))
        role.refresh_from_db()
        self.assertEqual(role.permissions, ['role:edit'])

    def test_dead_license_overrides_are_removed_and_tier_features_recovers(self):
        actor = PlatformAccount.objects.create(username='cleanup-migration-actor', password='test-only')
        for feature, mode in (('ADVANCED_ANALYTICS', 'OFF'), ('WHITE_LABEL_API', 'FULL')):
            LicenseTierFeatureOverride.objects.create(tier='BASIC', feature=feature, mode=mode, updated_by=actor)
        LicenseTierFeatureOverride.objects.create(tier='BASIC', feature='PROMOTIONS', mode='FULL', updated_by=actor)
        with self.assertRaises(ValueError):
            tier_features('BASIC')
        module = import_module('stores.migrations.0057_remove_dead_license_feature_overrides')
        module.remove_dead_feature_overrides(apps, SimpleNamespace(connection=connection))
        features = tier_features('BASIC')
        self.assertEqual(features['PROMOTIONS']['mode'], 'FULL')
        self.assertNotIn('ADVANCED_ANALYTICS', features)
        self.assertFalse(
            LicenseTierFeatureOverride.objects.filter(feature__in=('ADVANCED_ANALYTICS', 'WHITE_LABEL_API')).exists()
        )
