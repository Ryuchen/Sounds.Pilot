from django.apps import apps
from django.db import connection
from django.test import TestCase
from types import SimpleNamespace

from console.initial_seed import seed_initial_data
from console.models import AdminRole, BusinessDictionaryItem, SalaryPlan
from stores.license_features import tier_features
from stores.models import LicenseTierFeatureOverride


class InitialSeedSmokeTests(TestCase):
    def test_fresh_initial_seed_is_clean_and_restorable(self):
        self.assertEqual(BusinessDictionaryItem.objects.count(), 12)
        perms = AdminRole.objects.get(code='super_admin').permissions
        self.assertNotIn('payment_fee:view', perms)
        self.assertNotIn('payment_fee:edit', perms)
        self.assertFalse(LicenseTierFeatureOverride.objects.filter(feature__in=('ADVANCED_ANALYTICS', 'WHITE_LABEL_API')).exists())
        self.assertIn('PROMOTIONS', tier_features('BASIC'))
        SalaryPlan.objects.all().delete()
        BusinessDictionaryItem.objects.all().delete()
        seed_initial_data(apps, SimpleNamespace(connection=connection))
        self.assertEqual(BusinessDictionaryItem.objects.count(), 12)
        self.assertEqual(SalaryPlan.objects.count(), 8)
