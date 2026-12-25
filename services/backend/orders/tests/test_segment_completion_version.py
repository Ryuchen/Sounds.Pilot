"""结单截图版本标识：同一张图多次读取不变，替换后必变。"""
import hashlib

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from club_accounts.services import get_or_create_account_for_legacy_user
from orders.models import Order, OrderOriginalAttribution, OrderParticipationSegment
from orders.serializers import OrderSerializer
from orders.tests.factories import make_order, make_provider, make_user
from orders.tests.test_release_flow import screenshot


class SegmentCompletionVersionTest(TestCase):
    def setUp(self):
        self.customer = make_user()
        self.provider = make_provider()
        self.account = get_or_create_account_for_legacy_user(self.provider)
        self.order = make_order(self.customer, provider=self.provider, status=Order.Status.IN_SERVICE)
        self.attribution = OrderOriginalAttribution.objects.create(
            order=self.order, original_amount=self.order.amount, status='ACTIVE')
        now = timezone.now()
        self.segment = OrderParticipationSegment.objects.create(
            attribution=self.attribution, provider_account=self.account, slot=1,
            original_share=self.order.amount, accepted_at=now, started_at=now, released_at=now)

    def read(self):
        request = APIRequestFactory().get(f'/api/orders/orders/{self.order.pk}/')
        request.account = self.account
        data = OrderSerializer(self.order, context={'request': request}).data
        return next(row for row in data['my_participation_segments'] if row['id'] == self.segment.pk)

    def upload(self):
        self.segment.completion_image = screenshot()
        self.segment.save(update_fields=['completion_image'])
        self.segment.refresh_from_db()

    def expected_version(self):
        return hashlib.sha256(self.segment.completion_image.name.encode('utf-8')).hexdigest()[:32]

    def test_without_image_the_version_is_empty(self):
        row = self.read()
        self.assertEqual(row['completion_image_version'], '')
        self.assertEqual(row['completion_image_url'], '')

    def test_same_image_keeps_one_version_across_reads(self):
        self.upload()
        first, second = self.read(), self.read()
        self.assertEqual(first['completion_image_version'], self.expected_version())
        self.assertEqual(first['completion_image_version'], second['completion_image_version'])
        self.assertTrue(first['completion_image_version'])

    def test_replacing_the_image_changes_the_version(self):
        self.upload()
        before = self.read()['completion_image_version']
        self.upload()
        after = self.read()['completion_image_version']
        self.assertEqual(after, self.expected_version())
        self.assertNotEqual(before, after)

    def test_version_never_exposes_the_storage_path(self):
        self.upload()
        row = self.read()
        self.assertNotIn(self.segment.completion_image.name, row['completion_image_version'])
        self.assertEqual(len(row['completion_image_version']), 32)
