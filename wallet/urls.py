from django.urls import path

from wallet.views import (
    RechargeCallbackView,
    RechargeHistoryView,
    RechargeInitiateView,
    WalletDetailView,
)

app_name = "wallet"

urlpatterns = [
    path("", WalletDetailView.as_view(), name="detail"),
    path("recharge/", RechargeInitiateView.as_view(), name="recharge-initiate"),
    path("recharge/callback/", RechargeCallbackView.as_view(), name="recharge-callback"),
    path("recharges/", RechargeHistoryView.as_view(), name="recharge-history"),
]
