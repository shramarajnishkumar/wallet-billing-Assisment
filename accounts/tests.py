import re
from unittest.mock import patch

import pytest
from django.core import mail
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User


@pytest.mark.django_db
class TestEmailRegistrationAndVerification:
    def setup_method(self):
        self.client = APIClient()

    def test_register_requires_email_verification_before_login(self):
        register_url = reverse("accounts:register")
        login_url = reverse("accounts:login")

        resp = self.client.post(
            register_url,
            {
                "email": "alice@example.com",
                "password": "StrongPassword123!",  # pragma: allowlist secret
                "role": "USER",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.data["user"]["is_email_verified"] is False
        assert len(mail.outbox) == 1

        # Unverified user cannot log in yet
        login_resp = self.client.post(
            login_url,
            {
                "email": "alice@example.com",
                "password": "StrongPassword123!",  # pragma: allowlist secret
            },
            format="json",
        )
        assert login_resp.status_code == status.HTTP_401_UNAUTHORIZED

        # Extract verification path from the email body
        match = re.search(r"(/api/auth/verify-email/[^/\s]+/[^/\s]+/)", mail.outbox[0].body)
        assert match is not None
        assert "=\n" not in mail.outbox[0].message().as_string()
        verify_resp = self.client.get(match.group(1))
        assert verify_resp.status_code == status.HTTP_200_OK

        # Verified user can now log in and receive JWT tokens
        login_resp = self.client.post(
            login_url,
            {
                "email": "alice@example.com",
                "password": "StrongPassword123!",  # pragma: allowlist secret
            },
            format="json",
        )
        assert login_resp.status_code == status.HTTP_200_OK
        assert "access" in login_resp.data
        assert "refresh" in login_resp.data

    def test_invalid_verification_link_returns_400(self):
        url = reverse("accounts:verify-email", kwargs={"uidb64": "invalid", "token": "bad-token"})
        resp = self.client.get(url)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
class TestGoogleLogin:
    def setup_method(self):
        self.client = APIClient()

    def test_google_login_creates_verified_user_and_returns_jwt(self, settings):
        settings.GOOGLE_CLIENT_ID = "test-google-client-id"
        url = reverse("accounts:google-login")

        mock_payload = {
            "email": "bob@gmail.com",
            "email_verified": True,
            "given_name": "Bob",
            "family_name": "Smith",
        }
        with patch(
            "accounts.services.google_id_token.verify_oauth2_token", return_value=mock_payload
        ):
            resp = self.client.post(
                url,
                {"id_token": "valid-google-token", "role": "PROVIDER"},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK
        assert "access" in resp.data
        user = User.objects.get(email="bob@gmail.com")
        assert user.is_email_verified is True
        assert user.auth_provider == User.AuthProvider.GOOGLE
        assert user.role == User.Role.PROVIDER

    def test_google_login_rejects_invalid_token(self, settings):
        settings.GOOGLE_CLIENT_ID = "test-google-client-id"
        url = reverse("accounts:google-login")

        with patch(
            "accounts.services.google_id_token.verify_oauth2_token",
            side_effect=ValueError("Invalid token"),
        ):
            resp = self.client.post(url, {"id_token": "bad-token"}, format="json")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
