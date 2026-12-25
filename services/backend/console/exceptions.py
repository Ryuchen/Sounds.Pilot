from rest_framework.views import exception_handler as drf_exception_handler


def console_exception_handler(exc, context):
    """将 DRF 异常统一包成 {code, msg, errors}；白名单业务异常额外带 errorCode。"""
    response = drf_exception_handler(exc, context)
    if response is None:
        return None

    detail = response.data
    msg = '请求失败'
    if isinstance(detail, dict):
        if 'detail' in detail:
            msg = str(detail['detail'])
        else:
            first = next(iter(detail.values()), None)
            if isinstance(first, (list, tuple)) and first:
                msg = str(first[0])
            elif first is not None:
                msg = str(first)
    elif isinstance(detail, (list, tuple)) and detail:
        msg = str(detail[0])

    # 只有白名单里的业务异常才带 errorCode；普通校验错误带通用码会让前端误按业务码分支。
    response.data = {
        'code': response.status_code,
        'msg': msg,
        'errors': detail,
    }
    error_code = getattr(exc, 'default_code', None)
    if error_code in ('STORE_CLOSURE_RESTRICTED', 'STORE_CLOSURE_STATUS_UNAVAILABLE',
                      'WALLET_BOOK_WRITE_PAUSED', 'WALLET_BOOK_GATE_UNAVAILABLE', 'WALLET_BOOK_READ_UNAVAILABLE',
                      'WALLET_UNIT_CHANGED',
                      'CHECKIN_SPEND_REVIEW'):
        response.data['errorCode'] = error_code
    if response.status_code == 409 and error_code in (
            'REFUND_REQUEST_CONFLICT', 'REFUND_RECEIPT_REVIEW',
            'REQUEST_ID_CONFLICT', 'FUND_RESULT_UNAVAILABLE', 'CANCEL_STATE_CHANGED'):
        response.data['errorCode'] = error_code
    if error_code in ('GIFT_LIABILITY_CONFLICT', 'GIFT_LIABILITY_NOT_PERFORMED',
                      'GIFT_LIABILITY_NOT_FOUND', 'GIFT_LIABILITY_FORBIDDEN',
                      'GIFT_LIABILITY_INVALID', 'GIFT_LIABILITY_SHORTFALL'):
        response.data['errorCode'] = error_code
    if response.status_code == 429:
        import math
        wait = max(1, math.ceil(getattr(exc, 'wait', None) or 1))
        response.data.update(errorCode='ORDER_RATE_LIMITED' if hasattr(exc, 'traffic_action') else 'RATE_LIMITED', retry_after=wait)
        if hasattr(exc, 'traffic_mode'):
            response.data.update(traffic_mode=exc.traffic_mode, traffic_action=exc.traffic_action)
        response['Retry-After'] = str(wait)
    return response
