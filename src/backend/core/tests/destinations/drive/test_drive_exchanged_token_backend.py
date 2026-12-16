"""Tests for DriveUserExchangedTokenBackend: Menshen token exchange (RFC 8693)."""

# pylint: disable=protected-access

import base64
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch
from urllib.parse import parse_qs

from django.utils import timezone

import pytest
import responses
from cryptography.fernet import Fernet
from freezegun import freeze_time
from menshen_client import TokenType
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError

from core import factories
from core.destinations.drive.drive_backend import (
    DriveAuthMode,
    DriveTokenExpired,
    DriveUserExchangedTokenBackend,
    DriveUserTokenBackend,
    clear_drive_tokens,
    describe_drive_tokens,
    get_drive_auth_mode,
    make_user_drive_backend,
    uses_user_identity,
)
from core.encryption import decrypt_token, encrypt_token
from core.factories import latest_token
from core.retrying_session import limited_retries

pytestmark = pytest.mark.django_db

TEST_KEY = Fernet.generate_key().decode()
NOW = datetime(2026, 11, 5, 10, 0, 0, tzinfo=dt_timezone.utc)
MENSHEN_URL = "https://menshen.example.com/auth/token/exchange/"
OIDC_TOKEN_URL = "https://oidc.example.com/token"
DRIVE_ITEMS_URL = "https://drive.example.com/external_api/v1.0/items/"


@pytest.fixture(autouse=True)
def exchange_settings(settings):
    """Encrypt the test tokens with a throwaway key and configure Menshen."""
    settings.OIDC_TOKENS_ENCRYPTION_KEY = TEST_KEY
    settings.DRIVE_AUTH_MODE = "user_exchanged_token"
    settings.DRIVE_API_BASE_URL = "https://drive.example.com"
    settings.OIDC_OP_TOKEN_ENDPOINT = OIDC_TOKEN_URL
    settings.OIDC_RP_CLIENT_ID = "osmose-client"
    settings.OIDC_RP_CLIENT_SECRET = "osmose-secret"
    settings.MENSHEN_SERVER_ROOT_URL = "https://menshen.example.com"
    settings.MENSHEN_CLIENT_ID = "migrator"
    settings.MENSHEN_CLIENT_SECRET = "migrator-secret"
    settings.MENSHEN_REQUESTS_TIMEOUT = 12.0
    settings.DRIVE_TOKEN_EXCHANGE_AUDIENCE = "drive"
    settings.DRIVE_TOKEN_EXCHANGE_SCOPE = "openid email"
    # Retries without waiting.
    settings.DRIVE_RETRY_MAX_ATTEMPTS = 3
    settings.DRIVE_RETRY_WAIT_MIN = 0
    settings.DRIVE_RETRY_WAIT_MULTIPLIER = 0


def _exchange_body(access_token="exchanged-tok", expires_in=3 * 24 * 3600):
    """A Menshen token exchange response (RFC 8693)."""
    return {
        "access_token": access_token,
        "issued_token_type": TokenType.ACCESS_TOKEN.value,
        "token_type": "bearer",
        "expires_in": expires_in,
        "grants": [],
    }


@pytest.fixture(name="http")
def fixture_http():
    """Intercept every HTTP call: one not registered by the test fails."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


@pytest.fixture(name="menshen")
def fixture_menshen(http):
    """Menshen exchanges the ProConnect token for a 3-day Drive token."""
    return http.post(MENSHEN_URL, json=_exchange_body())


def _make_user(
    access_token="proconnect-tok",
    refresh_token="refresh-tok",
    expires_at=NOW + timedelta(minutes=30),
    exchanged_token="",
    exchanged_expires_at=None,
):
    """Create a user with tokens encrypted as stored in the real DB."""
    return factories.UserFactory(
        oidc_access_token=encrypt_token(access_token) if access_token else "",
        oidc_refresh_token=encrypt_token(refresh_token) if refresh_token else "",
        oidc_token_expires_at=expires_at,
        drive_exchanged_token=encrypt_token(exchanged_token) if exchanged_token else "",
        drive_exchanged_token_expires_at=exchanged_expires_at,
    )


def _stored(user, backend):
    """The plain access token of user's last stored Token on backend."""
    return decrypt_token(latest_token(user, backend).access_token)


# ---------------------------------------------------------------------------
# Auth mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode, backend_class, user_identity",
    [
        ("user_exchanged_token", DriveUserExchangedTokenBackend, True),
        ("user_token", DriveUserTokenBackend, True),
    ],
)
def test_make_user_drive_backend_follows_the_auth_mode(
    settings, mode, backend_class, user_identity
):
    """Each user mode builds its own backend, acting as the user."""
    settings.DRIVE_AUTH_MODE = mode

    assert isinstance(make_user_drive_backend(_make_user()), backend_class)
    assert uses_user_identity() is user_identity


def test_invalid_auth_mode_falls_back_to_the_service_account(settings):
    """A mistyped mode must not act as the user."""
    settings.DRIVE_AUTH_MODE = "user-exchanged-token"

    assert get_drive_auth_mode() is DriveAuthMode.SERVICE_ACCOUNT
    assert uses_user_identity() is False


# ---------------------------------------------------------------------------
# exchange()
# ---------------------------------------------------------------------------


@freeze_time(NOW)
def test_exchange_stores_the_exchanged_token(menshen):
    """The ProConnect token is exchanged for Drive, and the result stored apart."""
    user = _make_user()

    DriveUserExchangedTokenBackend(user).exchange()

    assert menshen.call_count == 1
    request = menshen.calls[0].request
    assert parse_qs(request.body) == {
        "subject_token": ["proconnect-tok"],
        "subject_token_type": [TokenType.ACCESS_TOKEN.value],
        "grant_type": ["urn:ietf:params:oauth:grant-type:token-exchange"],
        "audience": ["drive"],
        "scope": ["openid email"],
    }
    credentials = base64.b64encode(b"migrator:migrator-secret").decode()
    assert request.headers["Authorization"] == f"Basic {credentials}"
    assert request.headers["X-Request-ID"]
    assert request.req_kwargs["timeout"] == 12.0
    exchanged = latest_token(user, "drive_exchanged")
    assert decrypt_token(exchanged.access_token) == "exchanged-tok"
    assert exchanged.expires_at == NOW + timedelta(days=3)
    assert _stored(user, "drive") == "proconnect-tok"


@freeze_time(NOW)
def test_exchange_refreshes_an_expired_proconnect_token_first(http, menshen):
    """An expired subject token is refreshed, and stored, before the exchange."""
    user = _make_user(expires_at=NOW - timedelta(seconds=1))
    proconnect = http.post(
        OIDC_TOKEN_URL, json={"access_token": "new-proconnect-tok", "expires_in": 3600}
    )

    DriveUserExchangedTokenBackend(user).exchange()

    assert proconnect.call_count == 1
    assert parse_qs(menshen.calls[0].request.body)["subject_token"] == [
        "new-proconnect-tok"
    ]
    assert _stored(user, "drive") == "new-proconnect-tok"
    assert _stored(user, "drive_exchanged") == "exchanged-tok"


@freeze_time(NOW)
def test_exchange_retries_transient_failures(http):
    """A Menshen 5xx is retried by the session, with the same request id."""
    http.post(MENSHEN_URL, status=503)
    http.post(MENSHEN_URL, json=_exchange_body())
    user = _make_user()

    DriveUserExchangedTokenBackend(user).exchange()

    request_ids = {call.request.headers["X-Request-ID"] for call in http.calls}
    assert len(http.calls) == 2
    assert len(request_ids) == 1
    assert _stored(user, "drive_exchanged") == "exchanged-tok"


@freeze_time(NOW)
def test_exchange_attempts_are_capped_by_limited_retries(http):
    """At migration launch the web request caps the Menshen attempts too."""
    http.post(MENSHEN_URL, status=503)

    with limited_retries(max_attempts=1), pytest.raises(HTTPError):
        DriveUserExchangedTokenBackend(_make_user()).exchange()

    assert len(http.calls) == 1


@pytest.mark.parametrize(
    "response, expected, attempts",
    [
        ({"status": 400, "json": {"error": "invalid_grant"}}, DriveTokenExpired, 1),
        ({"status": 401, "json": {"error": "invalid_client"}}, HTTPError, 1),
        ({"status": 400, "body": "<html>Bad Request</html>"}, HTTPError, 1),
        ({"status": 503}, HTTPError, 3),
        ({"body": RequestsConnectionError("refused")}, RequestsConnectionError, 3),
        ({"status": 200, "json": {"unexpected": "body"}}, RequestsConnectionError, 1),
        (
            {"status": 200, "body": "<html>Not Menshen</html>"},
            RequestsConnectionError,
            1,
        ),
    ],
)
@freeze_time(NOW)
def test_exchange_failures_are_mapped_and_store_nothing(
    http, response, expected, attempts
):
    """A refused ProConnect token asks for a new login; other failures are
    raised as the request errors callers already handle."""
    http.post(MENSHEN_URL, **response)
    user = _make_user()

    with (
        patch("core.menshen.logger") as mock_logger,
        pytest.raises(expected) as exc_info,
    ):
        DriveUserExchangedTokenBackend(user).exchange()

    assert len(http.calls) == attempts
    assert latest_token(user, "drive_exchanged") is None
    message, *args = mock_logger.warning.call_args.args
    assert message % tuple(args) == (
        f"Drive (Menshen) token exchange failed for user {user.id}: {args[-1]}"
    )
    if expected is HTTPError:
        assert exc_info.value.response.status_code == response["status"]


@freeze_time(NOW)
def test_expired_exchanged_token_menshen_4xx_keeps_its_response(http):
    """A Menshen 4xx during a migration carries its response: the Drive calls
    that log it read the status and body instead of breaking."""
    user = _make_user(
        exchanged_token="old-exchanged-tok",
        exchanged_expires_at=NOW - timedelta(seconds=1),
    )
    http.post(MENSHEN_URL, status=403, json={"error": "invalid_client"})

    with pytest.raises(HTTPError) as exc_info:
        DriveUserExchangedTokenBackend(user).create_folder("Workspace")

    assert exc_info.value.response.status_code == 403
    assert exc_info.value.response.json() == {"error": "invalid_client"}


def test_exchange_with_an_unrefreshable_proconnect_token_asks_for_a_login(http):
    """Without a usable ProConnect token there is nothing to exchange."""
    user = _make_user(
        refresh_token="", expires_at=timezone.now() - timedelta(seconds=1)
    )

    with pytest.raises(DriveTokenExpired):
        DriveUserExchangedTokenBackend(user).exchange()

    assert not http.calls


# ---------------------------------------------------------------------------
# Using the stored token
# ---------------------------------------------------------------------------


@freeze_time(NOW)
def test_stored_exchanged_token_is_sent_to_drive_without_exchanging(http):
    """A Celery task uses the token exchanged at launch, even once the
    ProConnect token has expired."""
    user = _make_user(
        expires_at=NOW - timedelta(hours=1),
        exchanged_token="stored-exchanged-tok",
        exchanged_expires_at=NOW + timedelta(days=2),
    )
    drive = http.post(DRIVE_ITEMS_URL, json={"id": "root-uuid"})

    DriveUserExchangedTokenBackend(user).create_folder("Workspace")

    assert len(http.calls) == 1
    assert (
        drive.calls[0].request.headers["Authorization"] == "Bearer stored-exchanged-tok"
    )


@freeze_time(NOW)
def test_expired_exchanged_token_is_exchanged_again(menshen):
    """Past its expiry, the token is exchanged again while ProConnect allows it."""
    user = _make_user(
        exchanged_token="old-exchanged-tok",
        exchanged_expires_at=NOW - timedelta(seconds=1),
    )

    token = DriveUserExchangedTokenBackend(user).get_token()

    assert token == "exchanged-tok"
    assert menshen.call_count == 1
    # Exchanged again into the same row.
    exchanged = latest_token(user, "drive_exchanged")
    assert decrypt_token(exchanged.access_token) == "exchanged-tok"
    assert user.tokens.filter(backend="drive_exchanged").count() == 1


def test_login_leaves_the_exchanged_token_alone():
    """Each login overwrites the ProConnect tokens, never the exchanged one."""
    # pylint: disable-next=import-outside-toplevel
    from core.authentication.backends import OIDCAuthenticationBackend

    user = _make_user(
        exchanged_token="stored-exchanged-tok",
        exchanged_expires_at=timezone.now() + timedelta(days=2),
    )
    backend = OIDCAuthenticationBackend()
    backend._token_info = {"refresh_token": "new-refresh", "expires_in": 60}

    backend._persist_oidc_tokens(user, "new-proconnect-tok")

    assert _stored(user, "drive") == "new-proconnect-tok"
    assert _stored(user, "drive_exchanged") == "stored-exchanged-tok"


# ---------------------------------------------------------------------------
# Token helpers
# ---------------------------------------------------------------------------


@freeze_time(NOW)
def test_describe_drive_tokens_in_exchange_mode():
    """The logs show the exchanged token and the ProConnect tokens it relies on."""
    user = _make_user(
        exchanged_token="stored-exchanged-tok",
        exchanged_expires_at=NOW + timedelta(days=2),
    )

    assert describe_drive_tokens(user) == (
        f"Drive (Menshen) tokens for user {user.id}: exchanged token present, "
        "expires at 2026-11-07T10:00:00+00:00 (in 172800s); ProConnect access "
        "token present, expires at 2026-11-05T10:30:00+00:00 (in 1800s); "
        "ProConnect refresh token present"
    )


def test_clear_drive_tokens_clears_the_exchanged_token():
    """Resetting the Drive connection also drops the exchanged token."""
    user = _make_user(
        exchanged_token="stored-exchanged-tok",
        exchanged_expires_at=timezone.now() + timedelta(days=2),
    )

    clear_drive_tokens(user)

    for backend in ("drive", "drive_exchanged"):
        token = latest_token(user, backend)
        assert token.access_token == ""
        assert token.expires_at is None
