"""Menshen (RFC 8693) token exchange, shared by destination backends.

Only the client's protocol is used: requests are sent by each backend's
RetryingSession, so they get its retries, attempt caps, logs and X-Request-ID
header.
"""

import functools
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.utils import timezone

import structlog
from menshen_client import (
    Configuration,
    MenshenClientError,
    TokenExchangeProtocol,
    TokenExchangeRequest,
    TokenType,
)
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, RequestException

from core.backends.destination import DestinationTokenExpired
from core.encryption import decrypt_token, encrypt_token
from core.retrying_session import RetryingSession
from core.utils import (
    describe_access_expiry,
    describe_oauth_error,
    describe_request_error,
)

logger = structlog.get_logger(__name__)


@functools.cache
def get_menshen_protocol() -> TokenExchangeProtocol:
    """Prepare Menshen requests and parse their responses, from the settings,
    which do not change while the server runs."""
    return TokenExchangeProtocol(
        Configuration(
            client_id=settings.MENSHEN_CLIENT_ID,
            client_secret=settings.MENSHEN_CLIENT_SECRET,
            server_root_url=settings.MENSHEN_SERVER_ROOT_URL,
            requests_timeout=settings.MENSHEN_REQUESTS_TIMEOUT,
        )
    )


def is_invalid_grant(response) -> bool:
    """Whether a token endpoint refused the token itself (OAuth2's
    invalid_grant)."""
    if response.status_code != 400:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("error") == "invalid_grant"


class TokenExchangeMixin:
    """Exchange the user's token with Menshen for a token to the backend's
    service, stored on the user so queued Celery tasks can use it.

    The backend sets the class attributes below and provides `_user`, `session`
    (a RetryingSession), `_access_token` and `_token_expires_at`. It calls
    `_load_exchanged_token()` once built, and implements `_get_subject_token()`.
    The exchanged token is refreshed by exchanging again: `_refresh()`.
    """

    # User fields storing the exchanged token (encrypted) and its expiry.
    exchanged_token_field: str
    exchanged_token_expires_at_field: str
    # Settings holding the service's audience in Menshen and the requested scope.
    token_exchange_audience_setting: str
    token_exchange_scope_setting: str
    # Prefix of the log lines, e.g. "Drive (Menshen)".
    token_exchange_label: str
    # Raised when Menshen refuses the subject token: the user must log in again.
    token_expired_error: type[DestinationTokenExpired] = DestinationTokenExpired

    # Provided by the backend.
    _user: Any
    session: RetryingSession
    _access_token: str | None
    _token_expires_at: datetime | None

    def _get_subject_token(self) -> str:
        """Return the user's token to exchange."""
        raise NotImplementedError

    def _load_exchanged_token(self) -> None:
        """Use the exchanged token stored on the user, if any."""
        stored = getattr(self._user, self.exchanged_token_field)
        self._access_token = decrypt_token(stored) or None
        self._token_expires_at = getattr(
            self._user, self.exchanged_token_expires_at_field
        )

    def exchange(self) -> None:
        """Exchange the user's token for one to the service, and store it."""
        subject_token = self._get_subject_token()
        protocol = get_menshen_protocol()
        prepared = protocol.prepare_exchange(
            TokenExchangeRequest(
                subject_token=subject_token,
                subject_token_type=TokenType.ACCESS_TOKEN,
                audience=getattr(settings, self.token_exchange_audience_setting)
                or None,
                scope=getattr(settings, self.token_exchange_scope_setting) or None,
            )
        )
        try:
            response = self.session.request(
                prepared.method,
                prepared.url,
                data=prepared.data,
                auth=prepared.auth,
                headers=prepared.headers,
                timeout=prepared.timeout,
                # Replaying an exchange only issues another token.
                retry=True,
            )
            response.raise_for_status()
        except HTTPError as error:
            self._log_exchange_failure(
                f"Menshen returned {describe_oauth_error(error)}"
            )
            # Menshen refuses an expired or revoked subject token: logging in
            # again gives a fresh one. Other refusals are configuration errors.
            if is_invalid_grant(error.response):
                raise self.token_expired_error(
                    f"Menshen refused the token of user {self._user.email}."
                ) from error
            raise
        except RequestException as error:
            self._log_exchange_failure(
                f"Menshen request failed ({describe_request_error(error)})"
            )
            raise
        try:
            exchanged = protocol.parse_exchange_response(
                response.status_code, response.text, response.url
            )
        except MenshenClientError as error:
            # Menshen answered something that is not a token exchange response
            # (unexpected body, wrong URL): a server-side problem, raised as the
            # request errors callers already handle.
            self._log_exchange_failure(
                f"Menshen returned an invalid response ({type(error).__name__})"
            )
            raise RequestsConnectionError(
                f"Menshen returned an invalid response ({type(error).__name__})"
            ) from error
        self._access_token = exchanged.access_token
        self._token_expires_at = timezone.now() + timedelta(
            seconds=exchanged.expires_in
        )
        setattr(
            self._user, self.exchanged_token_field, encrypt_token(self._access_token)
        )
        setattr(
            self._user, self.exchanged_token_expires_at_field, self._token_expires_at
        )
        self._user.save(
            update_fields=[
                self.exchanged_token_field,
                self.exchanged_token_expires_at_field,
                "updated_at",
            ]
        )
        logger.info(
            "%s token exchange succeeded for user %s: new exchanged token %s",
            self.token_exchange_label,
            self._user.id,
            describe_access_expiry(self._token_expires_at),
        )

    def _refresh(self) -> None:
        # The token is normally exchanged when the migration starts: exchange
        # again while the subject token can still be obtained.
        logger.info(
            "%s token exchange for user %s: %s",
            self.token_exchange_label,
            self._user.id,
            "exchanged token missing"
            if self._access_token is None
            else f"exchanged token {describe_access_expiry(self._token_expires_at)}",
        )
        self.exchange()

    def _log_exchange_failure(self, reason: str) -> None:
        logger.warning(
            "%s token exchange failed for user %s: %s",
            self.token_exchange_label,
            self._user.id,
            reason,
        )
