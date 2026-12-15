"""Tests for keeping alive the Resana sessions of queued or running migrations."""

import logging
from datetime import timedelta
from typing import Any
from unittest.mock import Mock

from django.core.management import call_command
from django.utils import timezone

import jwt
import pytest
import requests
from cryptography.fernet import Fernet

from core.encryption import decrypt_token, encrypt_token
from core.factories import MigrationRunFactory, UserFactory, latest_token, set_token
from core.models import MigrationRun, Token, User
from core.sources.resana import token_manager
from core.sources.resana.keepalive import (
    keep_resana_sessions_alive,
    tokens_of_active_resana_migrations,
)
from core.sources.resana.token_manager import ResanaTokenManager

pytestmark = pytest.mark.django_db

LOGGER_NAME = "core.sources.resana.keepalive"


def _sign(claims: dict[str, Any]) -> str:
    return jwt.encode(claims, "test-secret-long-enough-for-hs256", algorithm="HS256")


def _offline_jwt_expiring_in(delta: timedelta) -> str:
    exp = int((timezone.now() + delta).timestamp())
    return _sign({"typ": "Offline", "exp": exp})


def _access_jwt() -> str:
    return _sign({"exp": int((timezone.now() + timedelta(hours=3)).timestamp())})


@pytest.fixture(autouse=True)
def _resana_settings(settings: Any) -> None:
    settings.RESANA_KEYCLOAK_ENDPOINT = "https://kc.example.com/realms/ONHEXAGONE"
    settings.RESANA_MIGRATOR_CLIENT_ID = "resana-migrator"
    settings.RESANA_MIGRATOR_CLIENT_SECRET = "s3cr3t"
    settings.RESANA_WEB_ENDPOINT = "https://resana.example.com"
    settings.OIDC_TOKENS_ENCRYPTION_KEY = Fernet.generate_key().decode()


def _bridge_session(*args: Any, **kwargs: Any) -> dict[str, str]:
    return {
        "plateformeSessionId": "new-sess",
        "interstis_access": _access_jwt(),
        "csrfToken": "new-csrf",
    }


@pytest.fixture(name="keycloak")
def keycloak_fixture(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Fake Keycloak and Resana bridge behind the token manager."""
    fake = Mock(
        return_value={
            "access_token": "kc-access",
            "refresh_token": _offline_jwt_expiring_in(timedelta(hours=1)),
        }
    )
    monkeypatch.setattr(token_manager, "refresh_offline_token", fake)
    monkeypatch.setattr(token_manager, "create_bridge_session", _bridge_session)
    return fake


def _connected_user(offline_expires_in: timedelta = timedelta(minutes=10)) -> User:
    """A user whose access token is valid for 2 h and whose offline token
    reaches its idle deadline after offline_expires_in."""
    return UserFactory(
        resana_access_token=encrypt_token("current-access"),
        resana_refresh_token=encrypt_token(
            _offline_jwt_expiring_in(offline_expires_in)
        ),
        resana_session_id=encrypt_token("old-sess"),
        resana_csrf_token=encrypt_token("old-csrf"),
        resana_token_expires_at=timezone.now() + timedelta(hours=2),
    )


def _connected_user_login(user: User) -> None:
    """A new Resana login of user, stored beside the older ones."""
    Token.objects.create(
        user=user,
        backend=Token.Backend.RESANA,
        access_token=encrypt_token("newer-access"),
        refresh_token=encrypt_token(_offline_jwt_expiring_in(timedelta(hours=1))),
        expires_at=timezone.now() + timedelta(hours=2),
    )


def _migration(
    user: User, status: str = MigrationRun.Status.PENDING, source_type: str = "resana"
) -> None:
    """Record a run of the user from a source, with its Resana login if any."""
    MigrationRunFactory(
        user=user,
        status=status,
        workspace__source_type=source_type,
        source_token=(
            latest_token(user, Token.Backend.RESANA)
            if source_type == "resana"
            else None
        ),
    )


def _events(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    """The keep-alive warnings and errors, as (event, user id) pairs."""
    return [
        (record.getMessage(), record.user_id)
        for record in caplog.records
        if record.name == LOGGER_NAME and record.levelno >= logging.WARNING
    ]


def _keycloak_refusal() -> requests.HTTPError:
    response = requests.Response()
    response.status_code = 400
    return requests.HTTPError("400 Bad Request", response=response)


@pytest.mark.parametrize("status", MigrationRun.IN_PROGRESS_STATUSES)
def test_tokens_of_active_resana_migrations_selects_queued_and_running(
    status: str,
) -> None:
    """A Resana run waiting in the queue or running keeps its login alive."""
    user = _connected_user()
    _migration(user, status=status)

    assert list(tokens_of_active_resana_migrations()) == [
        latest_token(user, Token.Backend.RESANA)
    ]


@pytest.mark.parametrize(
    "status",
    [
        MigrationRun.Status.SUCCESS,
        MigrationRun.Status.FAILURE,
        MigrationRun.Status.CLEARED,
    ],
)
def test_tokens_of_active_resana_migrations_ignores_finished_migrations(
    status: str,
) -> None:
    """Nothing needs the session of a run that is over."""
    _migration(_connected_user(), status=status)

    assert not tokens_of_active_resana_migrations().exists()


def test_tokens_of_active_resana_migrations_ignores_other_sources() -> None:
    """A run from another source does not use the Resana session."""
    _migration(_connected_user(), source_type="filesystem")

    assert not tokens_of_active_resana_migrations().exists()


def test_tokens_of_active_resana_migrations_ignores_disconnected_logins() -> None:
    """Without an offline token there is nothing to keep alive."""
    user = _connected_user()
    set_token(user, Token.Backend.RESANA, refresh_token="")
    _migration(user)

    assert not tokens_of_active_resana_migrations().exists()


def test_tokens_of_active_resana_migrations_keeps_the_login_of_the_run() -> None:
    """A login after the run started does not replace the one the run uses."""
    user = _connected_user()
    _migration(user)
    used = latest_token(user, Token.Backend.RESANA)
    _connected_user_login(user)

    assert list(tokens_of_active_resana_migrations()) == [used]


def test_tokens_of_active_resana_migrations_lists_a_login_once() -> None:
    """Several runs on the same login refresh the session only once."""
    user = _connected_user()
    _migration(user)
    _migration(user, status=MigrationRun.Status.PROCESSING)

    assert list(tokens_of_active_resana_migrations()) == [
        latest_token(user, Token.Backend.RESANA)
    ]


def test_keep_alive_refreshes_an_offline_token_near_its_idle_deadline(
    keycloak: Mock,
) -> None:
    """The offline token of a queued migration is renewed before Keycloak ends
    it for inactivity."""
    user = _connected_user(offline_expires_in=timedelta(minutes=10))
    _migration(user)
    new_offline = _offline_jwt_expiring_in(timedelta(hours=1))
    keycloak.return_value = {"access_token": "kc-access", "refresh_token": new_offline}

    keep_resana_sessions_alive()

    assert keycloak.call_count == 1
    user.refresh_from_db()
    assert decrypt_token(latest_token(user, "resana").refresh_token) == new_offline


def test_keep_alive_leaves_a_fresh_offline_token_alone(
    keycloak: Mock,
) -> None:
    """No Keycloak call while the offline token is far from its deadline."""
    user = _connected_user(offline_expires_in=timedelta(minutes=50))
    _migration(user)

    keep_resana_sessions_alive()

    assert keycloak.call_count == 0
    user.refresh_from_db()
    assert decrypt_token(latest_token(user, "resana").access_token) == "current-access"


def test_keep_alive_skips_users_without_active_migration(
    keycloak: Mock,
) -> None:
    """A connected user with no migration in progress is not refreshed."""
    _connected_user(offline_expires_in=timedelta(minutes=10))

    keep_resana_sessions_alive()

    assert keycloak.call_count == 0


def test_keep_alive_drops_a_refused_offline_token(
    keycloak: Mock,
) -> None:
    """A refused offline token is dropped, the access token kept for the run."""
    user = _connected_user()
    _migration(user)
    keycloak.side_effect = _keycloak_refusal()

    keep_resana_sessions_alive()

    user.refresh_from_db()
    assert latest_token(user, "resana").refresh_token == ""
    assert latest_token(user, "resana").access_token != ""


def test_keep_alive_clears_an_expired_session(
    keycloak: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """Once both tokens are dead, the session is cleared and logged expired."""
    user = _connected_user()
    set_token(user, "resana", expires_at=timezone.now() - timedelta(minutes=1))
    user.save()
    _migration(user)
    keycloak.side_effect = _keycloak_refusal()

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        keep_resana_sessions_alive()

    user.refresh_from_db()
    assert latest_token(user, "resana").access_token == ""
    assert _events(caplog) == [("resana_session_expired", str(user.id))]


@pytest.mark.usefixtures("keycloak")
def test_keep_alive_goes_on_after_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected error for one user does not stop the others."""
    failing = _connected_user()
    _migration(failing)
    other = _connected_user(offline_expires_in=timedelta(minutes=50))
    _migration(other)

    original = ResanaTokenManager.get_valid_token
    served = []

    def get_valid_token(manager: ResanaTokenManager, *args: Any, **kwargs: Any) -> str:
        served.append(manager.user.id)
        if manager.user.id == failing.id:
            raise RuntimeError("boom")
        return original(manager, *args, **kwargs)

    monkeypatch.setattr(ResanaTokenManager, "get_valid_token", get_valid_token)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        keep_resana_sessions_alive()

    assert _events(caplog) == [("resana_session_keepalive_failed", str(failing.id))]
    assert set(served) == {failing.id, other.id}


def test_keep_alive_network_error_keeps_the_tokens(keycloak: Mock) -> None:
    """Keycloak unreachable: the tokens stay for the next pass, 15 min later."""
    user = _connected_user()
    _migration(user)
    stored = latest_token(user, "resana").refresh_token
    keycloak.side_effect = requests.ConnectionError("down")

    keep_resana_sessions_alive()

    assert keycloak.call_count == 1
    user.refresh_from_db()
    assert latest_token(user, "resana").refresh_token == stored


def test_keep_resana_sessions_alive_command_logs_the_users_count(
    keycloak: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """The CronJob command runs a pass and logs how many logins it covers."""
    _migration(_connected_user(offline_expires_in=timedelta(minutes=50)))

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        call_command("keep_resana_sessions_alive")

    assert keycloak.call_count == 0
    [record] = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert record.getMessage() == "resana_sessions_keepalive"
    assert record.tokens == 1
