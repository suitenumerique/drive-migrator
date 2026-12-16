"""Tests for the shared Menshen (RFC 8693) token exchange."""

# pylint: disable=protected-access

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

from django.utils import timezone

import pytest
import responses
from cryptography.fernet import Fernet
from freezegun import freeze_time
from menshen_client import TokenType

from core import menshen
from core.backends.destination import DestinationTokenExpired
from core.encryption import decrypt_token
from core.menshen import TokenExchangeMixin, get_menshen_protocol
from core.retrying_session import RetryingSession


def test_menshen_protocol_is_configured_from_the_settings(settings):
    """Requests are prepared for the configured Menshen server and client."""
    settings.MENSHEN_SERVER_ROOT_URL = "https://menshen.example.com"
    settings.MENSHEN_CLIENT_ID = "migrator"
    settings.MENSHEN_CLIENT_SECRET = "migrator-secret"
    settings.MENSHEN_REQUESTS_TIMEOUT = 12.0

    config = get_menshen_protocol().config

    assert config.client_id == "migrator"
    assert config.client_secret == "migrator-secret"
    assert config.token_url == "https://menshen.example.com/auth/token/exchange/"
    assert config.requests_timeout == 12.0


# ---------------------------------------------------------------------------
# TokenExchangeMixin
# ---------------------------------------------------------------------------

MENSHEN_URL = "https://menshen.example.com/auth/token/exchange/"


class ServiceTokenExpired(DestinationTokenExpired):
    """The service backend's own expired token error."""


class ServiceBackend(TokenExchangeMixin):
    """A backend of another service, storing its token in the given row."""

    token_exchange_audience_setting = "SERVICE_TOKEN_EXCHANGE_AUDIENCE"
    token_exchange_scope_setting = "SERVICE_TOKEN_EXCHANGE_SCOPE"
    token_exchange_label = "Service (Menshen)"
    token_expired_error = ServiceTokenExpired

    def __init__(self, user, token):
        self._user = user
        self._token = token
        self.session = RetryingSession("DRIVE", logging.getLogger(__name__))
        self._load_exchanged_token()

    def _get_subject_token(self) -> str:
        return "subject-tok"


@pytest.fixture(name="service_user")
def fixture_service_user(settings):
    """A user of the service, whose exchanged token is not stored yet."""
    settings.OIDC_TOKENS_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.MENSHEN_SERVER_ROOT_URL = "https://menshen.example.com"
    settings.SERVICE_TOKEN_EXCHANGE_AUDIENCE = "service"
    settings.SERVICE_TOKEN_EXCHANGE_SCOPE = "files"
    return SimpleNamespace(
        id=42,
        email="user@example.com",
    )


@pytest.fixture(name="service_token")
def fixture_service_token():
    """The row of the exchanged token, not stored yet."""
    return SimpleNamespace(access_token="", expires_at=None, save=MagicMock())


@freeze_time("2026-12-11 10:00:00")
def test_token_exchange_mixin_uses_the_backend_configuration(
    service_user, service_token
):
    """The exchange is sent with the backend's audience and scope, and stored in
    the backend's row."""
    with responses.RequestsMock() as http:
        menshen_call = http.post(
            MENSHEN_URL,
            json={
                "access_token": "service-tok",
                "issued_token_type": TokenType.ACCESS_TOKEN.value,
                "token_type": "bearer",
                "expires_in": 3600,
                "grants": [],
            },
        )
        with patch.object(menshen, "logger") as mock_logger:
            backend = ServiceBackend(service_user, service_token)
            backend.exchange()

    form = parse_qs(menshen_call.calls[0].request.body)
    assert form["audience"] == ["service"]
    assert form["scope"] == ["files"]
    assert decrypt_token(service_token.access_token) == "service-tok"
    assert service_token.expires_at == timezone.now() + timedelta(hours=1)
    service_token.save.assert_called_once_with()
    assert mock_logger.info.call_args.args[1] == "Service (Menshen)"
    assert ServiceBackend(service_user, service_token)._access_token == "service-tok"


def test_token_exchange_mixin_raises_the_backend_expired_error(
    service_user, service_token
):
    """A refused subject token raises the backend's own expired token error."""
    with responses.RequestsMock() as http:
        http.post(MENSHEN_URL, status=400, json={"error": "invalid_grant"})
        with pytest.raises(ServiceTokenExpired):
            ServiceBackend(service_user, service_token).exchange()

    service_token.save.assert_not_called()
