from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsUserRole
from wallet.models import RechargeTransaction
from wallet.serializers import (
    RechargeCallbackSerializer,
    RechargeInitiateSerializer,
    RechargeTransactionSerializer,
    WalletSerializer,
)
from wallet.services import (
    WalletError,
    get_or_create_wallet,
    initiate_recharge,
    process_recharge_callback,
)


class WalletDetailView(APIView):
    """Return the authenticated user's current wallet balance."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        wallet = get_or_create_wallet(request.user)
        return Response(WalletSerializer(wallet).data, status=status.HTTP_200_OK)


class RechargeInitiateView(APIView):
    """Initiate a pending mock wallet recharge for the authenticated user."""

    permission_classes = [IsUserRole]

    def post(self, request):
        serializer = RechargeInitiateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            recharge_tx = initiate_recharge(
                user=request.user,
                amount=serializer.validated_data["amount"],
            )
        except WalletError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            RechargeTransactionSerializer(recharge_tx).data,
            status=status.HTTP_201_CREATED,
        )


class RechargeCallbackView(APIView):
    """Mock payment gateway callback that credits the wallet at most once."""

    permission_classes = [AllowAny]

    def post(self, request):
        serializer = RechargeCallbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            recharge_tx, credited_now = process_recharge_callback(
                reference=serializer.validated_data["reference"],
                callback_status=serializer.validated_data["status"],
            )
        except WalletError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                "transaction": RechargeTransactionSerializer(recharge_tx).data,
                "credited": credited_now,
            },
            status=status.HTTP_200_OK,
        )


class RechargeHistoryView(generics.ListAPIView):
    """List recharge transactions belonging to the authenticated user."""

    serializer_class = RechargeTransactionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return RechargeTransaction.objects.filter(user=self.request.user)
