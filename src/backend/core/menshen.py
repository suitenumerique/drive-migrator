"""Menshen (RFC 8693) token exchange protocol, shared by destination backends.

Only the protocol is used: requests are sent by each backend's RetryingSession, so
they get its retries, attempt caps, logs and X-Request-ID header.
"""

from django.conf import settings

from menshen_client import Configuration, TokenExchangeProtocol


def get_menshen_protocol() -> TokenExchangeProtocol:
    """Prepare Menshen requests and parse their responses, from the settings."""
    return TokenExchangeProtocol(
        Configuration(
            client_id=settings.MENSHEN_CLIENT_ID,
            client_secret=settings.MENSHEN_CLIENT_SECRET,
            server_root_url=settings.MENSHEN_SERVER_ROOT_URL,
            requests_timeout=settings.MENSHEN_REQUESTS_TIMEOUT,
        )
    )
