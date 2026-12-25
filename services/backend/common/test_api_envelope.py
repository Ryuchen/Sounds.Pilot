import json

from django.test import SimpleTestCase

from common.errors import DomainError
from common.api_envelope import (
    STATUS_ERROR_CODES, django_error_response, error_from, error_from_status, error_payload,
    error_response, fail, json_response,
)


class ErrorPayloadTests(SimpleTestCase):
    def test_payload_has_three_canonical_keys(self):
        self.assertEqual(
            error_payload(409, 'REFUND_REQUEST_CONFLICT', '该订单正在退款，请稍后再试'),
            {'code': 409, 'errorCode': 'REFUND_REQUEST_CONFLICT', 'msg': '该订单正在退款，请稍后再试'},
        )

    def test_extra_fields_are_kept(self):
        payload = error_payload(400, 'INVALID', '字段有误', data={'fields': ['amount']})
        self.assertEqual(payload['data'], {'fields': ['amount']})
        self.assertEqual(payload['code'], 400)

    def test_json_response_sets_no_store(self):
        response = json_response({'ok': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Pragma'], 'no-cache')

    def test_error_response_carries_status_and_no_store(self):
        response = error_response(503, 'UNAVAILABLE', '暂不可用')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['errorCode'], 'UNAVAILABLE')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_fail_uses_explicit_business_code(self):
        response = fail('缺少参数', 400, code='PLATFORM_LOGIN_INVALID')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {'code': 400, 'errorCode': 'PLATFORM_LOGIN_INVALID', 'msg': '缺少参数'},
        )

    def test_fail_is_the_same_response_as_error_response(self):
        response = fail('暂不可用', 503, code='UNAVAILABLE')
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Pragma'], 'no-cache')
        self.assertEqual(
            response.data, error_response(503, 'UNAVAILABLE', '暂不可用').data,
        )

    def test_error_from_status_names_the_code_by_http_status(self):
        response = error_from_status(404, '门店不存在')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.data, {'code': 404, 'errorCode': 'NOT_FOUND', 'msg': '门店不存在'},
        )

    def test_error_from_status_keeps_extra_fields(self):
        response = error_from_status(409, '冲突', data={'id': 7})
        self.assertEqual(response.data['errorCode'], 'CONFLICT')
        self.assertEqual(response.data['data'], {'id': 7})

    def test_every_status_error_code_is_upper_snake(self):
        for status, code in STATUS_ERROR_CODES.items():
            self.assertGreaterEqual(status, 400)
            self.assertEqual(code, code.upper())
            self.assertRegex(code, r'^[A-Z][A-Z_]+$')

    def test_fail_requires_business_code(self):
        with self.assertRaises(TypeError):
            fail('缺少参数')  # noqa: PLW0108 - 故意漏传 code

    def test_django_error_response_is_renderable_outside_drf_views(self):
        # 中间件/纯 Django 视图直接返回 DRF Response 会在 render() 报
        # `.accepted_renderer not set`；这条契约由下面三项锁住。
        response = django_error_response(404, 'STORE_NOT_FOUND', '门店不存在')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            json.loads(response.content),
            {'code': 404, 'errorCode': 'STORE_NOT_FOUND', 'msg': '门店不存在'},
        )
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Pragma'], 'no-cache')

    def test_error_from_uses_domain_exception_status_and_code(self):
        error = DomainError('门店不存在', status=404, code='STORE_NOT_FOUND')
        response = error_from(error)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['errorCode'], 'STORE_NOT_FOUND')
        self.assertEqual(response.data['msg'], '门店不存在')

    def test_error_from_only_exposes_data_for_closure_errors(self):
        from orders.refund_math import RefundError
        from stores.closure import ClosureError

        refund = RefundError('退款分摊异常', data={'detail': '不应透出'})
        refund.status = 409
        refund_response = error_from(refund)
        self.assertEqual(
            set(refund_response.data), {'code', 'errorCode', 'msg'},
        )
        self.assertNotIn('data', refund_response.data)

        plain = DomainError('普通错误', status=400, code='PLAIN_ERROR')
        plain.data = {'detail': '不应透出'}
        self.assertNotIn('data', error_from(plain).data)

        closure = ClosureError(
            '门店仍有未清事项', 409, 'CLOSURE_NOT_READY',
            data={'blocking_reasons': ['FUNDS_REVIEW_REQUIRED']},
        )
        closure_response = error_from(closure)
        self.assertEqual(closure_response.status_code, 409)
        self.assertEqual(
            closure_response.data['data'],
            {'blocking_reasons': ['FUNDS_REVIEW_REQUIRED']},
        )
        empty_closure = ClosureError('无附加数据', 409, 'CLOSURE_NOT_READY', data={})
        self.assertNotIn('data', error_from(empty_closure).data)
