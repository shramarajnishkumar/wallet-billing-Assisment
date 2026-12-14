from email.charset import Charset

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import EmailMessage
from django.urls import reverse
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from accounts.models import User


class AuthError(Exception):
    """Domain error raised for invalid verification or OAuth tokens."""


class _UnwrappedEmailMessage(EmailMessage):
    """Avoid quoted-printable 76-char line wrapping that splits verification URLs."""

    def message(self, *args, **kwargs):
        msg = super().message(*args, **kwargs)
        if msg.get_content_type() == "text/plain":
            charset = Charset("utf-8")
            charset.body_encoding = None
            msg.replace_header("Content-Transfer-Encoding", "8bit")
            msg.set_payload(self.body, charset=charset)
        return msg


def send_verification_email(user: User, request) -> str:
    """Generate a signed verification link and send it to the user's email."""
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    relative_url = reverse(
        "accounts:verify-email",
        kwargs={"uidb64": uidb64, "token": token},
    )
    verification_url = request.build_absolute_uri(relative_url)

    _UnwrappedEmailMessage(
        subject="Verify your email address",
        body=(
            "Welcome! Please verify your email address by opening the link below:\n\n"
            f"{verification_url}\n"
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
    ).send(fail_silently=False)
    return verification_url


def verify_email_token(uidb64: str, token: str) -> User:
    """Validate the verification link token and mark the user's email verified."""
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist) as exc:
        raise AuthError("Invalid or expired verification link.") from exc

    if not default_token_generator.check_token(user, token):
        raise AuthError("Invalid or expired verification link.")

    if not user.is_email_verified:
        user.is_email_verified = True
        user.save(update_fields=["is_email_verified"])
    return user


def authenticate_with_google(raw_id_token: str, role: str = User.Role.USER) -> User:
    """Verify a Google ID token and return or provision the matching user."""
    if not settings.GOOGLE_CLIENT_ID:
        raise AuthError("Google login is not configured on the server.")

    try:
        payload = google_id_token.verify_oauth2_token(
            raw_id_token,
            google_requests.Request(),
            settings.GOOGLE_CLIENT_ID,
        )
    except ValueError as exc:
        raise AuthError("Invalid Google ID token.") from exc

    email = payload.get("email")
    if not email or not payload.get("email_verified"):
        raise AuthError("Google account email is missing or not verified.")

    normalized_email = User.objects.normalize_email(email)
    user, created = User.objects.get_or_create(
        email=normalized_email,
        defaults={
            "username": normalized_email,
            "first_name": payload.get("given_name", ""),
            "last_name": payload.get("family_name", ""),
            "role": role,
            "is_email_verified": True,
            "auth_provider": User.AuthProvider.GOOGLE,
        },
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    elif not user.is_email_verified:
        user.is_email_verified = True
        user.save(update_fields=["is_email_verified"])

    return user
