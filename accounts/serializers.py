from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from accounts.models import User


class RegisterSerializer(serializers.ModelSerializer):
    """Validate and register a new user or provider with email and password."""

    password = serializers.CharField(write_only=True, min_length=8)

    class Meta:
        model = User
        fields = ("id", "email", "password", "role", "is_email_verified")
        read_only_fields = ("id", "is_email_verified")

    def validate_email(self, value: str) -> str:
        normalized = User.objects.normalize_email(value)
        if User.objects.filter(email__iexact=normalized).exists():
            raise serializers.ValidationError("An account with this email already exists.")
        return normalized

    def validate_password(self, value: str) -> str:
        validate_password(value)
        return value

    def create(self, validated_data: dict) -> User:
        return User.objects.create_user(
            email=validated_data["email"],
            password=validated_data["password"],
            role=validated_data.get("role", User.Role.USER),
            auth_provider=User.AuthProvider.EMAIL,
        )


class EmailTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Issue JWT tokens only after the user's email address is verified."""

    def validate(self, attrs: dict) -> dict:
        data = super().validate(attrs)
        if not self.user.is_email_verified:
            raise AuthenticationFailed(
                "Please verify your email address before logging in.",
                code="email_not_verified",
            )
        data["user"] = UserProfileSerializer(self.user).data
        return data


class ResendVerificationSerializer(serializers.Serializer):
    """Accept an email address to re-send a verification link."""

    email = serializers.EmailField()


class GoogleLoginSerializer(serializers.Serializer):
    """Validate a Google OAuth2 ID token and optional role for first-time login."""

    id_token = serializers.CharField(write_only=True)
    role = serializers.ChoiceField(choices=User.Role.choices, default=User.Role.USER)


class UserProfileSerializer(serializers.ModelSerializer):
    """Public profile representation without sensitive fields."""

    class Meta:
        model = User
        fields = ("id", "email", "role", "is_email_verified", "auth_provider")
        read_only_fields = fields
