from django.db import IntegrityError
from common.params import truthy
from stores.db import transaction
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from orders.models import ServiceItem
from wallet.book_snapshot import wallet_book_read
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
from wallet.money import LEGACY_COIN_UNITS
from .models import Coupon, UserCoupon
from .serializers import CouponSerializer, UserCouponSerializer
from common.api_envelope import error_from_status


class CouponListView(APIView):
    """可领取的优惠券列表（带当前用户是否已领标记）。"""
    permission_classes = [IsClubAccountAuthenticated]

    @wallet_book_read
    def get(self, request):
        from django.db.models import Q
        from .claims import claimed_coupon_ids, used_qualification_ids
        from stores.license_benefits import check_new_benefits
        admission, _ = check_new_benefits('PROMOTIONS')
        coupons = list(Coupon.objects.filter(is_active=True, is_public=True).filter(
            Q(valid_to__isnull=True) | Q(valid_to__gt=timezone.now())))
        claimed_ids = claimed_coupon_ids(request.account, coupons)
        serializer = CouponSerializer(coupons, many=True, context={'claimed_ids': claimed_ids, 'license_admission': admission,
            'used_qualification_ids': used_qualification_ids(request.account, coupons)})
        return Response({'code': 0, 'data': serializer.data})


class CouponClaimView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, coupon_id):
        from .claims import claim
        try:
            claimed = claim(request.account, request.legacy_user, coupon_id)
        except Coupon.DoesNotExist:
            return error_from_status(404, '优惠券不存在')
        except IntegrityError:
            return error_from_status(400, '本周期或今日已领取该项资格券')

        replayed = bool(getattr(claimed, '_claim_replayed', False))
        return Response({'code': 0, 'msg': '该券已领取' if replayed else '领取成功',
                         'data': {'id': claimed.pk, 'status': claimed.availability_status,
                                  'replayed': replayed}})


class MyCouponListView(APIView):
    """我的优惠券。amount 使用本店当前 API 店币单位，按金额预筛门槛。"""
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        from .benefits import try_grant_periodic

        if request.account.account_type == ClubAccount.AccountType.BOSS:
            try:
                with transaction.atomic():
                    admit_wallet_write()
                    try_grant_periodic(request.account)
            except WalletBookWritePaused:
                pass
        return self._list(request)

    @wallet_book_read
    def _list(self, request):
        from orders.amount_contract import order_amount_units
        from .benefits import applies_to

        context = {}
        units = order_amount_units(context)
        qs = UserCoupon.objects.filter(account=request.account, business_cycle=request.account.business_cycle).select_related('coupon', 'account')

        usable = request.query_params.get('usable')
        if truthy(usable):
            from orders.purchase_benefits import usable_coupons
            qs = usable_coupons(request.account).select_related('account')
            amount = request.query_params.get('amount')
            if amount is not None:
                try:
                    amount_value = int(amount) * LEGACY_COIN_UNITS // units
                    qs = qs.filter(coupon__threshold__lte=amount_value)
                except (TypeError, ValueError):
                    pass

        service_id = request.query_params.get('service_id')
        if service_id and service_id.isdigit():
            service = ServiceItem.objects.filter(pk=int(service_id)).select_related('service_category','required_level').first()
            qs = [row for row in qs if service and applies_to(row.coupon, service)]
        serializer = UserCouponSerializer(qs, many=True, context=context)
        return Response({'code': 0, 'data': serializer.data})
