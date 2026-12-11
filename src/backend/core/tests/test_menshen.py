"""Tests for the shared Menshen (RFC 8693) token exchange protocol."""

from core.menshen import get_menshen_protocol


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
