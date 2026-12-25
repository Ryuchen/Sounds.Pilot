from django.urls import path
from .payees import WithdrawalAccountListView, WithdrawalAccountDetailView
from .withdraw_cancellation import WithdrawCancelView
from .deposit_applications import ProviderDepositApplicationView, ProviderDepositApplicationCancelView
from .store_card_owner_views import StoreCardOwnerView
from .store_card_refund_views import StoreCardRefundOwnerView
from .store_card_perk_views import StoreCardPerkClaimView, StoreCardPerkListView
from .wechat_recharge_views import (WeChatRechargeCheckoutView, WeChatRechargeStatusView,
                                    wechat_recharge_notification)
from .views import (
    DepositView,
    IncomeRecordsView,
    ProviderBenefitRecordsView,
    ReportListCreateView,
    ReportOrderChoicesView,
    ReportImageUploadView,
    ReportImageDeleteView,
    ReportSubmitView,
    ReportWithdrawView,
    TopupView,
    TransactionsView,
    WalletInfoView,
    WithdrawView,
)

urlpatterns = [
    path('info/', WalletInfoView.as_view()),
    path('store-cards/', StoreCardOwnerView.as_view(), name='wallet-store-cards'),
    path('store-cards/<int:card_id>/', StoreCardOwnerView.as_view(), name='wallet-store-card-detail'),
    path('store-cards/<int:card_id>/refunds/', StoreCardRefundOwnerView.as_view(), name='wallet-store-card-refunds'),
    path('store-cards/<int:card_id>/perks/', StoreCardPerkListView.as_view(), name='wallet-store-card-perks'),
    path('store-cards/<int:card_id>/perks/<int:perk_id>/claim/', StoreCardPerkClaimView.as_view(), name='wallet-store-card-perk-claim'),
    path('topup/', TopupView.as_view()),
    path('wechat-recharges/', WeChatRechargeCheckoutView.as_view()),
    path('wechat-recharges/<int:pk>/status/', WeChatRechargeStatusView.as_view()),
    path('wechat-recharges/notify/', wechat_recharge_notification),
    path('income/', IncomeRecordsView.as_view()),
    path('provider-benefits/', ProviderBenefitRecordsView.as_view()),
    path('withdraw/', WithdrawView.as_view()),
    path('withdraw/<int:pk>/cancel/', WithdrawCancelView.as_view()),
    path('withdraw-accounts/', WithdrawalAccountListView.as_view()),
    path('withdraw-accounts/<str:payee_method>/', WithdrawalAccountDetailView.as_view()),
    path('transactions/', TransactionsView.as_view()),
    path('reports/', ReportListCreateView.as_view()),
    path('report-order-choices/', ReportOrderChoicesView.as_view()),
    path('reports/<int:pk>/images/', ReportImageUploadView.as_view()),
    path('reports/<int:pk>/images/<int:image_id>/', ReportImageDeleteView.as_view()),
    path('reports/<int:pk>/submit/', ReportSubmitView.as_view()),
    path('reports/<int:pk>/withdraw/', ReportWithdrawView.as_view()),
    path('deposit/', DepositView.as_view()),
    path('deposit-applications/', ProviderDepositApplicationView.as_view()),
    path('deposit-applications/<int:pk>/cancel/', ProviderDepositApplicationCancelView.as_view()),
]
