from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView

from accounts.models import User
from accounts.serializers import (
    EmailTokenObtainPairSerializer,
    GoogleLoginSerializer,
    RegisterSerializer,
    ResendVerificationSerializer,
    UserProfileSerializer,
)
from accounts.services import (
    AuthError,
    authenticate_with_google,
    send_verification_email,
    verify_email_token,
)


class RegisterView(generics.CreateAPIView):
    """Register a new account with email/password and send a verification link."""

    serializer_class = RegisterSerializer
    permission_classes = [AllowAny]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        send_verification_email(user, request)
        return Response(
            {
                "user": UserProfileSerializer(user).data,
                "detail": (
                    "Registration successful. Please check your email to verify your account."
                ),
            },
            status=status.HTTP_201_CREATED,
        )


class VerifyEmailView(APIView):
    """Verify a user's email address from the signed link."""

    permission_classes = [AllowAny]

    def get(self, request, uidb64: str, token: str):
        try:
            verify_email_token(uidb64, token)
        except AuthError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": "Email verified successfully."}, status=status.HTTP_200_OK)


class ResendVerificationView(APIView):
    """Re-send the verification email without leaking whether the email exists."""

    permission_classes = [AllowAny]
    throttle_scope = "login"

    def post(self, request):
        serializer = ResendVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = User.objects.normalize_email(serializer.validated_data["email"])
        user = User.objects.filter(email__iexact=email).first()
        if user and not user.is_email_verified:
            send_verification_email(user, request)
        return Response(
            {"detail": "If that account exists and is unverified, a verification link was sent."},
            status=status.HTTP_200_OK,
        )


class EmailTokenObtainPairView(TokenObtainPairView):
    """JWT login endpoint requiring email, password, and verified email."""

    serializer_class = EmailTokenObtainPairSerializer
    throttle_scope = "login"


class GoogleLoginView(APIView):
    """Authenticate or register a user using a verified Google ID token."""

    permission_classes = [AllowAny]
    throttle_scope = "login"

    def post(self, request):
        serializer = GoogleLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            user = authenticate_with_google(
                raw_id_token=serializer.validated_data["id_token"],
                role=User.Role.USER,
            )
        except AuthError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        refresh = RefreshToken.for_user(user)
        return Response(
            {
                "refresh": str(refresh),
                "access": str(refresh.access_token),
                "user": UserProfileSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


class ProfileView(generics.RetrieveAPIView):
    """Return the authenticated user's profile and role."""

    serializer_class = UserProfileSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        return self.request.user
