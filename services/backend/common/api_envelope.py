"""后端 JSON 响应外壳：错误体与「不回缓存」的响应，全后端只在这里定义。

为什么单独成模块：`{'code', 'errorCode', 'msg'}` 这个错误外壳在迁移前被手写了
326 处，「Content-Type/缓存头」也在 4 个文件里各抄了一份。外壳是**对外契约**，
前端按它解包；分散实现时，加一个字段或改一次头就得全仓库搜索，且容易漏。

约定（改动前先看 `test_api_envelope.py`）：

- 错误体固定是 `code`（HTTP 状态码）+ `errorCode`（大写下划线业务码）+ `msg`
  （给人看的中文提示），三者在字典里的顺序不影响前端，但不要改键名。
- 敏感接口一律 `Cache-Control: no-store` + `Pragma: no-cache`，由
  `json_response()` 统一设置，不要在视图里各写一遍。
"""
from django.http import JsonResponse
from rest_framework.response import Response

#: 错误体固定键。新增字段走 `error_payload(..., **extra)`，不要另起外壳。
ERROR_KEYS = ('code', 'errorCode', 'msg')


def error_payload(status, error_code, message, **extra):
    """错误体字典。`extra` 用于个别接口的附加字段（如 `data`、`receipt_id`）。"""
    payload = {'code': status, 'errorCode': error_code, 'msg': message}
    payload.update(extra)
    return payload


def error_response(status, error_code, message, **extra):
    """错误响应，自带不回缓存头。"""
    return json_response(error_payload(status, error_code, message, **extra), status)


def _no_store(response):
    response['Cache-Control'] = 'no-store'
    response['Pragma'] = 'no-cache'
    return response


def json_response(payload, status=200):
    """普通 JSON 响应：统一加不回缓存头。"""
    response = Response(payload, status=status)
    return _no_store(response)


def django_error_response(status, error_code, message, **extra):
    """中间件和纯 Django 视图用的错误响应。

    DRF 的 `Response` 必须经过视图的内容协商才会渲染；中间件里直接返回它，
    Django 会在 `render()` 时报 `.accepted_renderer not set`（站点 500）。
    这类位置要用 Django 自己的 `JsonResponse`，错误体仍走 `error_payload`。
    """
    response = JsonResponse(error_payload(status, error_code, message, **extra), status=status)
    return _no_store(response)


def error_from(exc):
    """把带 `status` / `code` 的领域异常转成统一错误响应。

    闭店、返还、保证金这几类视图原来是各写一份 `_error(error)`：

        return _response({'code': error.status, 'errorCode': error.code, 'msg': str(error)}, error.status)

    四处完全一样，收成这一个。要求的异常属性：`status`（HTTP 状态码）、`code`
    （业务码）——`common.errors.DomainError` 的子类天然满足。只有显式声明
    `expose_error_data = True` 且携带非空 dict `data` 的领域异常（当前限定闭店
    `ClosureError` 体系）才透出 `data`，其他异常的响应体保持三键契约不变。
    """
    extra = {}
    data = getattr(exc, 'data', None)
    if (getattr(exc, 'expose_error_data', False) is True
            and isinstance(data, dict) and data):
        extra['data'] = data
    return error_response(exc.status, exc.code, str(exc), **extra)


def fail(message, status=400, *, code):
    """业务失败响应，等同 `error_response(status, code, message)`。

    保留这个名字是因为视图里「先写提示语、再写状态码」读起来更顺；两种写法产出
    完全相同的错误体与缓存头（`error_response` 是唯一实现，这里只转参数顺序）。
    `code` 必须显式给出，避免抄错到别的模块的默认业务码。
    """
    return error_response(status, code, message)


#: 旧接口迁移期的缺省业务码：按 HTTP 状态给一个稳定的名字。
#: 前端真正要按业务分支的接口，仍应在调用点显式传自己的 code。
STATUS_ERROR_CODES = {
    400: 'BAD_REQUEST',
    401: 'UNAUTHORIZED',
    403: 'FORBIDDEN',
    404: 'NOT_FOUND',
    405: 'METHOD_NOT_ALLOWED',
    409: 'CONFLICT',
    410: 'GONE',
    413: 'PAYLOAD_TOO_LARGE',
    422: 'UNPROCESSABLE_ENTITY',
    429: 'TOO_MANY_REQUESTS',
    500: 'SERVER_ERROR',
    503: 'SERVICE_UNAVAILABLE',
}


def error_from_status(status, message, **extra):
    """旧接口迁移用：按 HTTP 状态给缺省业务码的错误响应。

    迁移前的写法是 `Response({'code': 400, 'msg': ...})`（不少还漏了 `status`，
    于是浏览器收到 200、只在 body 里写 400）。迁移时统一改成这个函数：`code` 与
    HTTP 状态一致，`errorCode` 取状态对应的缺省名，前端只需按状态处理就能工作。
    业务上需要区分「哪种 409」的接口，再在调用点改用 `error_response(status, '具体码', ...)`。
    """
    return error_response(status, STATUS_ERROR_CODES.get(status, 'ERROR'), message, **extra)

class NoStoreCacheMixin:
    """敏感视图统一不回缓存。

    以前有 7 个类各自重写一遍 `finalize_response`，只为加一行
    `Cache-Control: no-store`；少写一个就是从浏览器缓存里读到别人的数据。
    统一成混入后，`class Foo(NoStoreCacheMixin, APIView):` 即可。
    """

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        return _no_store(response)


class TransactionResponseMixin(NoStoreCacheMixin):
    """Keep existing business codes and complete the trial JSON envelope."""

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        data = getattr(response, 'data', None)
        if response.status_code in STATUS_ERROR_CODES and isinstance(data, dict) and 'msg' in data:
            data.setdefault('errorCode', STATUS_ERROR_CODES[response.status_code])
        return response
