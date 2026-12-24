from collections.abc import Mapping

from rest_framework.response import Response
from rest_framework.views import APIView

from .models import OtpCredential
from .otp import otp_login_gate, replace_otp
from .permissions import IsClubAccountAuthenticated
from common.api_envelope import error_from_status


def _no_store(response):
    response['Cache-Control'] = 'no-store'
    response['Pragma'] = 'no-cache'
    return response


class OtpSetupView(APIView):
    """Enroll the authenticated account, or replace its own factor via action=replace."""

    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = 'login'

    def get(self, request):
        return _no_store(Response({'code': 0, 'data': {
            'isOtpBound': OtpCredential.objects.filter(account=request.account).exists(),
        }}))

    def post(self, request):
        if not isinstance(request.data, Mapping):
            return _no_store(error_from_status(400, '验证请求格式不正确'))
        if request.data.get('action') == 'replace':
            return _no_store(replace_otp(request.account, request.data, request.path))
        result = otp_login_gate(request.account, request.data, 'setup', setup_only=True)
        if isinstance(result, Response):
            return _no_store(result)
        return _no_store(Response({'code': 0, 'data': {
            'isOtpBound': True, 'recoveryCodes': result['recoveryCodes'],
        }}))
