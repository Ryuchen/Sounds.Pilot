from django.db import transaction
from django.test import TestCase

from identifiers.models import EntityNumber
from identifiers.services import batch_entity_numbers, ensure_entity_number
from orders.models import GameCategory
from orders.tests.factories import make_service


class BatchEntityNumberFlushTests(TestCase):
    def test_batch_multiple_models_skips_rolled_back_savepoint_rows(self):
        with transaction.atomic(), batch_entity_numbers(transaction.get_connection()):
            kept = GameCategory.objects.create(name='批量发号保留')
            svc = make_service(name='批量发号验证商品')
            with transaction.atomic():
                rolled = GameCategory.objects.create(name='批量发号回滚')
                rolled_pk = rolled.pk
                transaction.set_rollback(True)

        kept_num = EntityNumber.objects.filter(entity_type='orders.gamecategory', entity_id=str(kept.pk))
        svc_num = EntityNumber.objects.filter(entity_type='orders.serviceitem', entity_id=str(svc.pk))
        self.assertEqual(kept_num.count(), 1)
        self.assertEqual(svc_num.count(), 1)
        self.assertTrue(kept_num.first().code.startswith('SL'))
        self.assertFalse(EntityNumber.objects.filter(entity_type='orders.gamecategory', entity_id=str(rolled_pk)).exists())

    def test_batch_does_not_duplicate_already_issued_entity_number(self):
        with transaction.atomic(), batch_entity_numbers(transaction.get_connection()):
            row = GameCategory.objects.create(name='已有编号跳过')
            EntityNumber.objects.create(code='SLPRESEED001A', entity_type='orders.gamecategory', entity_id=str(row.pk))

        nums = EntityNumber.objects.filter(entity_type='orders.gamecategory', entity_id=str(row.pk))
        self.assertEqual(nums.count(), 1)
        self.assertEqual(nums.first().code, 'SLPRESEED001A')
        ensure_entity_number(row)
        self.assertEqual(EntityNumber.objects.filter(entity_type='orders.gamecategory', entity_id=str(row.pk)).count(), 1)
