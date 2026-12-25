"""退款被明确业务拒绝时的 HTTP 状态码。

未执行退款就被拒绝的业务错误必须返回 400：前端按状态码判断「结果不明」并保留
待核对记录，HTTP 200 的错误外壳会被当成结果不明，锁死后续退款。
结果或状态冲突、需人工核对的场景保持 409。
"""
from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from console.views_orders import OrderViewSet
from orders.refunds import RefundError
from orders.tests import test_release_flow as flow


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class RefundRefusalStatusTest(APITestCase):
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    new_order = flow.ReleaseFlowTest.new_order

    def setUp(self):
        self.client = APIClient()
        flow.ReleaseFlowTest.setUp(self)
        self.order = self.new_order()
        self.login(self.admin)

    def refund(self):
        return self.client.post(f'/api/admin/orders/{self.order.pk}/refund/',
                                {'reason': '隔离拒绝状态码'}, format='json')

    def refuse(self, code, data=None):
        with patch.object(OrderViewSet, '_do_refund',
                          side_effect=RefundError('隔离拒绝', code=code, data=data)):
            return self.refund()

    def test_business_refusals_return_400(self):
        for code in ('REFUND_INVALID_AMOUNT', 'REFUND_LEDGER_INCOMPLETE', 'POINTS_REFUND_UNAVAILABLE',
                     'REFUND_CHANNEL_UNSUPPORTED', 'REFUND_SCOPED_ALLOCATION_REQUIRED',
                     'REFUND_PARTIAL_UNSETTLED', 'REFUND_INVALID_REQUEST', 'REFUND_NOT_ALLOWED'):
            with self.subTest(code=code):
                response = self.refuse(code)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual((response.data['code'], response.data['errorCode']), (400, code), response.data)

    def test_refusal_keeps_business_data(self):
        response = self.refuse('REFUND_INVALID_AMOUNT', data={'remaining_amount': 0})
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['data'], {'remaining_amount': 0}, response.data)

    def test_conflicts_and_reviews_stay_409(self):
        for code in ('REFUND_PLAN_CHANGED', 'REFUND_REQUEST_CONFLICT',
                     'GRAB_ROUND_REVIEW', 'GRAB_CANCEL_REVIEW_PENDING', 'REFUND_RECEIPT_REVIEW'):
            with self.subTest(code=code):
                response = self.refuse(code)
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual((response.data['code'], response.data['errorCode']), (409, code), response.data)

    def test_successful_refund_still_returns_200(self):
        data = self.ok(self.refund())
        self.assertEqual(data['id'], self.order.pk)

    def test_committed_refund_replay_verification_failure_stays_409_review(self):
        from types import SimpleNamespace
        from django.core.exceptions import ValidationError as DjangoValidationError

        committed = SimpleNamespace(pk=12345, operator_account_id=None)
        with patch('orders.refunds.replay_refund', return_value=committed), \
             patch('orders.referral_refund_funding.verify_replay',
                   side_effect=DjangoValidationError('推荐佣金凭据不一致')):
            response = self.client.post(
                f'/api/admin/orders/{self.order.pk}/refund/',
                {'reason': '核对原退款', 'client_request_id': 'refund-replay-review-1'},
                format='json',
            )
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data.get('errorCode'), 'REFUND_RECEIPT_REVIEW')
