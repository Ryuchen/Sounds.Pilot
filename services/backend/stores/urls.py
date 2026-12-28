from django.urls import path

from .views import AvailableStoresView, CurrentStoreView, StoreDetailView, StoreLogoUploadView, StoreManageView, StoreResumeProvisionView, StoreSwitchView
from .platform_guarantee import PublicStoreGuaranteeView
from .platform_closure import PlatformStoreClosureClearNonCashView, PublicStoreClosureView
from .platform_closure_returns import (
    PlatformClosureRefundConfirmView, PlatformStoreClosureReturnDetailView,
    PlatformStoreClosureReturnPaymentView, PlatformStoreClosureReturnPrepareView,
    PlatformStoreClosureReturnReleaseView, PlatformStoreClosureReturnsView,
    PlatformStoreClosureReturnTailView,
)
from .platform_closure_card_refunds import (
    PlatformClosureCardConfirmView, PlatformClosureCardsView,
    PlatformStoreClosureCardReturnDetailView, PlatformStoreClosureCardReturnPaymentView,
    PlatformStoreClosureCardReturnPrepareView, PlatformStoreClosureCardReturnReleaseView,
    PlatformStoreClosureCardReturnsView,
)
from .closure_finalize import PlatformStoreClosureFinalizeView

# Root URLconf includes these exact admin-origin routes. Simplified step endpoints
# (refunds/confirm-offline, cards/confirm-offline, clear-noncash, finalize) drive the
# admin UI; underlying atomic endpoints remain available for service-level tests and callers.
closure_return_urlpatterns = [
    path('api/admin/platform/store-management/<int:pk>/closure/refunds/confirm-offline',
         PlatformClosureRefundConfirmView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/refunds',
         PlatformStoreClosureReturnsView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/cards/confirm-offline',
         PlatformClosureCardConfirmView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/cards',
         PlatformClosureCardsView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/cards/<uuid:case_id>/release',
         PlatformStoreClosureCardReturnReleaseView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/returns',
         PlatformStoreClosureReturnsView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/returns/prepare',
         PlatformStoreClosureReturnPrepareView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/returns/<uuid:case_id>/record-payment',
         PlatformStoreClosureReturnPaymentView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/returns/<uuid:case_id>/settle-tail',
         PlatformStoreClosureReturnTailView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/returns/<uuid:case_id>/release',
         PlatformStoreClosureReturnReleaseView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/returns/<uuid:case_id>',
         PlatformStoreClosureReturnDetailView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/card-returns',
         PlatformStoreClosureCardReturnsView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/card-returns/prepare',
         PlatformStoreClosureCardReturnPrepareView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/card-returns/<uuid:case_id>/record-payment',
         PlatformStoreClosureCardReturnPaymentView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/card-returns/<uuid:case_id>/release',
         PlatformStoreClosureCardReturnReleaseView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/card-returns/<uuid:case_id>',
         PlatformStoreClosureCardReturnDetailView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/clear-noncash',
         PlatformStoreClosureClearNonCashView.as_view()),
    path('api/admin/platform/store-management/<int:pk>/closure/finalize',
         PlatformStoreClosureFinalizeView.as_view()),
]

urlpatterns = [
    path('current/', CurrentStoreView.as_view()),
    path('guarantee/', PublicStoreGuaranteeView.as_view()),
    path('closure/', PublicStoreClosureView.as_view()),
    path('available/', AvailableStoresView.as_view()),
    path('switch/', StoreSwitchView.as_view()),
    path('manage/', StoreManageView.as_view()),
    path('manage/logo-upload/', StoreLogoUploadView.as_view()),
    path('manage/<int:pk>/initialize/', StoreResumeProvisionView.as_view()),
    path('manage/<int:pk>/', StoreDetailView.as_view()),
]
