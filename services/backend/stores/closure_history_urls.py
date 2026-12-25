from django.urls import path

from .closure_history_views import (
    ClosureHistoryMeCardsView, ClosureHistoryMeOrdersView, ClosureHistoryMeSummaryView,
    ClosureHistoryMeTransactionsView, ClosureHistoryMeWithdrawalsView,
    ClosureHistorySessionView, ClosureHistoryStoreOrdersView,
    ClosureHistoryStoreTransactionsView,
)

urlpatterns = [
    path('session', ClosureHistorySessionView.as_view()),
    path('me/summary', ClosureHistoryMeSummaryView.as_view()),
    path('me/transactions', ClosureHistoryMeTransactionsView.as_view()),
    path('me/orders', ClosureHistoryMeOrdersView.as_view()),
    path('me/cards', ClosureHistoryMeCardsView.as_view()),
    path('me/withdrawals', ClosureHistoryMeWithdrawalsView.as_view()),
    path('store/orders', ClosureHistoryStoreOrdersView.as_view()),
    path('store/transactions', ClosureHistoryStoreTransactionsView.as_view()),
]
