"""Tests for RetryingSession, the requests.Session that retries transient failures."""

import logging
import ssl
from unittest.mock import ANY, MagicMock

import pytest
import requests
import structlog
import urllib3
from requests.exceptions import ChunkedEncodingError, ProxyError, SSLError, Timeout
from requests.exceptions import ConnectionError as RequestsConnectionError

from core.retrying_session import RetryingSession, limited_retries, same_request_id

URL = "https://api.example.com/items"
LOGGER_NAME = "core.tests.retrying_session"


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    """Skip real sleeping so retry tests run instantly."""
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda *_args, **_kwargs: None)


@pytest.fixture(name="retry_settings", autouse=True)
def fixture_retry_settings(settings):
    """Give the fake TEST integration the same defaults as the real ones."""
    settings.TEST_RETRY_MAX_ATTEMPTS = 3
    settings.TEST_RETRY_WAIT_MULTIPLIER = 2
    settings.TEST_RETRY_WAIT_MIN = 2
    return settings


@pytest.fixture(name="base_request")
def fixture_base_request(monkeypatch):
    """Mock the underlying requests.Session.request the retrying layer wraps."""
    mock_request = MagicMock()
    monkeypatch.setattr(requests.Session, "request", mock_request)
    yield mock_request


def _session():
    return RetryingSession("TEST", logging.getLogger(LOGGER_NAME))


def _response(status_code):
    response = MagicMock()
    response.status_code = status_code
    return response


def test_get_is_retried_on_timeout(base_request):
    """A GET that times out is replayed and the later success is returned."""
    ok = _response(200)
    base_request.side_effect = [Timeout("read timed out"), ok]

    result = _session().get(URL, timeout=30)

    assert result is ok
    assert base_request.call_count == 2


def test_get_is_retried_on_connection_error(base_request):
    """A GET that hits a connection error is replayed."""
    ok = _response(200)
    base_request.side_effect = [RequestsConnectionError("reset"), ok]

    assert _session().get(URL) is ok
    assert base_request.call_count == 2


def test_get_is_retried_on_server_error_response(base_request):
    """A 5xx response is transient: the GET is replayed."""
    ok = _response(200)
    base_request.side_effect = [_response(504), ok]

    assert _session().get(URL) is ok
    assert base_request.call_count == 2


def test_get_returns_last_server_error_response_once_attempts_are_exhausted(
    base_request,
):
    """After the last attempt the 5xx response is handed back, so the caller's
    raise_for_status() still raises as it did without the retrying layer."""
    last = _response(503)
    base_request.side_effect = [_response(502), _response(504), last]

    assert _session().get(URL) is last
    assert base_request.call_count == 3


def test_get_reraises_timeout_once_attempts_are_exhausted(base_request):
    """A GET that keeps timing out raises the original Timeout."""
    base_request.side_effect = Timeout("read timed out")

    with pytest.raises(Timeout):
        _session().get(URL)

    assert base_request.call_count == 3


def test_get_is_not_retried_on_client_error_response(base_request):
    """A 4xx is permanent and must fail fast."""
    not_found = _response(404)
    base_request.return_value = not_found

    assert _session().get(URL) is not_found
    base_request.assert_called_once()


def test_post_is_not_retried_by_default(base_request):
    """A POST may have side effects, so it is never replayed unless asked."""
    base_request.side_effect = Timeout("read timed out")

    with pytest.raises(Timeout):
        _session().post(URL, json={})

    base_request.assert_called_once()


def test_post_opted_in_to_retry_is_retried(base_request):
    """A read-only POST can opt in to retries with retry=True."""
    ok = _response(200)
    base_request.side_effect = [Timeout("read timed out"), ok]

    assert _session().post(URL, json={}, retry=True) is ok
    assert base_request.call_count == 2


def test_get_opted_out_of_retry_is_not_retried(base_request):
    """A GET can opt out of retries, e.g. when its caller already retries."""
    base_request.side_effect = Timeout("read timed out")

    with pytest.raises(Timeout):
        _session().get(URL, retry=False)

    base_request.assert_called_once()


def test_retry_flag_is_not_forwarded_to_requests(base_request):
    """requests.Session.request does not know the retry keyword."""
    base_request.return_value = _response(200)

    _session().post(URL, json={"a": 1}, retry=True)

    _, kwargs = base_request.call_args
    assert "retry" not in kwargs
    assert kwargs["json"] == {"a": 1}


def test_max_attempts_is_read_at_call_time(base_request, retry_settings):
    """Overriding the setting after the session is built is honored."""
    session = _session()
    retry_settings.TEST_RETRY_MAX_ATTEMPTS = 5
    base_request.side_effect = Timeout("read timed out")

    with pytest.raises(Timeout):
        session.get(URL)

    assert base_request.call_count == 5


def test_each_retry_is_logged_at_info(base_request, caplog):
    """Every replay is announced at INFO, before sleeping."""
    base_request.side_effect = [Timeout("read timed out"), _response(200)]

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _session().get(URL)

    infos = [
        r for r in caplog.records if r.levelno == logging.INFO and r.name == LOGGER_NAME
    ]
    assert len(infos) == 1
    assert "Retrying" in infos[0].getMessage()


def test_final_failure_is_logged_at_error_with_method_and_url(base_request, caplog):
    """Giving up is logged once at ERROR, naming the request that failed."""
    base_request.side_effect = Timeout("read timed out")

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(Timeout):
            _session().get(URL)

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert "GET" in message
    assert URL in message
    assert "3 attempt(s)" in message


def test_final_server_error_is_logged_at_error(base_request, caplog):
    """Exhausting attempts on 5xx responses is logged at ERROR too."""
    base_request.return_value = _response(504)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _session().get(URL)

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "504" in errors[0].getMessage()


def test_query_string_is_not_logged(base_request, caplog):
    """A presigned URL carries its signature in the query string: it is kept out
    of the logged URL and of the logged error, which urllib3 fills with the URL."""
    base_request.side_effect = RequestsConnectionError(
        "Max retries exceeded with url: /items?X-Amz-Signature=secret"
    )

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(RequestsConnectionError):
            _session().put(f"{URL}?X-Amz-Signature=secret", data=b"x", retry=True)

    retry_records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert retry_records
    for record in retry_records:
        assert "secret" not in record.getMessage()
        assert URL in record.getMessage()


def test_get_is_retried_on_a_body_cut_short(base_request):
    """A connection dropped while reading the body is as transient as a timeout."""
    ok = _response(200)
    base_request.side_effect = [ChunkedEncodingError("IncompleteRead"), ok]

    assert _session().get(URL) is ok
    assert base_request.call_count == 2


@pytest.mark.parametrize(
    "error",
    [SSLError("EOF occurred in violation of protocol"), ProxyError("reset by peer")],
)
def test_transient_tls_and_proxy_errors_are_retried(base_request, error):
    """A TLS handshake cut by a load balancer or a restarting proxy is transient."""
    ok = _response(200)
    base_request.side_effect = [error, ok]

    assert _session().get(URL) is ok
    assert base_request.call_count == 2


def _certificate_error():
    """Build the SSLError requests raises when the certificate can't be verified."""
    reason = urllib3.exceptions.SSLError(
        ssl.SSLCertVerificationError("certificate verify failed")
    )
    return SSLError(urllib3.exceptions.MaxRetryError(None, "/items", reason=reason))


def test_certificate_errors_are_not_retried(base_request):
    """A certificate that can't be verified fails every attempt: raised at once."""
    base_request.side_effect = _certificate_error()

    with pytest.raises(SSLError):
        _session().get(URL)

    base_request.assert_called_once()


def test_limited_retries_caps_attempts_inside_the_block(base_request):
    """A web request that must answer quickly can cap the attempts of every call."""
    base_request.side_effect = Timeout("read timed out")

    with limited_retries(max_attempts=1), pytest.raises(Timeout):
        _session().get(URL)

    assert base_request.call_count == 1


def test_limited_retries_is_reset_after_the_block(base_request):
    """Calls made after the block get the configured attempts back."""
    base_request.side_effect = Timeout("read timed out")
    with limited_retries(max_attempts=1):
        pass

    with pytest.raises(Timeout):
        _session().get(URL)

    assert base_request.call_count == 3


def test_limited_retries_never_raises_the_configured_attempts(base_request):
    """The cap only lowers the attempts, it never adds some."""
    base_request.side_effect = Timeout("read timed out")

    with limited_retries(max_attempts=10), pytest.raises(Timeout):
        _session().get(URL)

    assert base_request.call_count == 3


def test_discarded_server_error_responses_are_closed(base_request, retry_settings):
    """A retried 5xx response is closed so its pooled connection is released;
    the response handed back to the caller is left open."""
    retry_settings.TEST_RETRY_MAX_ATTEMPTS = 2
    first, last = _response(502), _response(503)
    base_request.side_effect = [first, last]

    assert _session().get(URL) is last

    first.close.assert_called_once()
    last.close.assert_not_called()


def test_query_passed_as_params_is_not_logged(base_request, caplog):
    """urllib3 puts the prepared URL, params included, in its error message."""
    base_request.side_effect = RequestsConnectionError(
        "Max retries exceeded with url: /users/?q=jane%40example.com (Caused by X)"
    )

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(RequestsConnectionError):
            _session().get(URL, params={"q": "jane@example.com"})

    assert caplog.records
    for record in caplog.records:
        assert "jane" not in record.getMessage()


def test_query_is_not_logged_on_a_real_connection_error(caplog):
    """Same check against the error urllib3 actually raises, on a refused port."""
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(RequestsConnectionError):
            _session().put(
                "http://127.0.0.1:9/file?X-Amz-Signature=secret",
                data=b"x",
                timeout=1,
                retry=True,
            )

    assert caplog.records
    for record in caplog.records:
        assert "secret" not in record.getMessage()


def test_query_with_unencoded_quotes_is_fully_redacted(base_request, caplog):
    """requests leaves quotes and parentheses unencoded in a URL string: the
    redaction must not stop at them and leak the rest of the query."""
    base_request.side_effect = RequestsConnectionError(
        "Max retries exceeded with url: /users?search=O'Brien&token=abc (Caused by X)"
    )

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(RequestsConnectionError):
            _session().get(f"{URL}?search=O'Brien&token=abc")

    assert caplog.records
    for record in caplog.records:
        assert "Brien" not in record.getMessage()
        assert "token=abc" not in record.getMessage()


def _request_logs(console_logs):
    """Return the logs of the requests sent by the session, without logger and level."""
    return [
        {key: value for key, value in log.items() if key not in ("logger", "level")}
        for log in console_logs
        if log["logger"] == "core.retrying_session"
    ]


def test_each_attempt_is_logged_with_the_request_id_it_sends(
    base_request, console_logs
):
    """Every attempt of a call sends and logs the same request id."""
    base_request.side_effect = [Timeout("read timed out"), _response(200)]

    _session().get(f"{URL}?token=secret")

    request_id = base_request.call_args.kwargs["headers"]["X-Request-ID"]
    assert [call.kwargs["headers"] for call in base_request.call_args_list] == [
        {"X-Request-ID": request_id},
        {"X-Request-ID": request_id},
    ]
    assert _request_logs(console_logs) == [
        {
            "event": "http_request",
            "service": "test",
            "method": "GET",
            "url": URL,
            "request_id": request_id,
            "error": "Timeout",
            "duration_ms": ANY,
        },
        {
            "event": "http_request",
            "service": "test",
            "method": "GET",
            "url": URL,
            "request_id": request_id,
            "status": 200,
            "duration_ms": ANY,
        },
    ]


def test_the_calls_of_a_same_request_id_block_share_their_request_id(base_request):
    """A retry loop calling the session again keeps one request id."""
    base_request.return_value = _response(200)

    with same_request_id():
        _session().post(URL)
        _session().get(URL)
    _session().get(URL)

    first, second, outside = (
        call.kwargs["headers"]["X-Request-ID"] for call in base_request.call_args_list
    )
    assert first == second != outside


@pytest.mark.parametrize(
    "context, prefix",
    [
        ({"task_id": "task-1", "request_id": "request-1"}, "app_task-1_"),
        ({"request_id": "request-1"}, "app_request-1_"),
        ({}, "app_"),
    ],
)
def test_the_request_id_holds_the_task_or_request_making_the_call(
    base_request, settings, context, prefix
):
    """The request id of a call starts with its Celery task, or else its request."""
    settings.REQUEST_ID_PREFIX = "app"
    base_request.return_value = _response(200)

    with structlog.contextvars.bound_contextvars(**context):
        _session().get(URL)
        with same_request_id():
            _session().get(URL)

    for call in base_request.call_args_list:
        request_id = call.kwargs["headers"]["X-Request-ID"]
        assert request_id.startswith(prefix)
        assert len(request_id) == len(prefix) + 16


def test_a_path_holding_a_file_name_is_not_logged(base_request, console_logs):
    """A call passing log_path=False is logged with the host of its URL only."""
    base_request.return_value = _response(200)

    _session().put(f"{URL}/report.pdf", data=b"x", log_path=False)

    assert _request_logs(console_logs) == [
        {
            "event": "http_request",
            "service": "test",
            "method": "PUT",
            "url": "https://api.example.com",
            "request_id": ANY,
            "status": 200,
            "duration_ms": ANY,
        },
    ]


def _resana_session():
    return RetryingSession("RESANA", logging.getLogger(LOGGER_NAME))


def _resana_messages(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER_NAME and "Resana HTTP" in record.getMessage()
    ]


def test_resana_http_is_not_logged_at_info(base_request, caplog):
    """Resana query/response bodies stay off production info logs."""
    response = _response(200)
    response.text = '{"folders":[]}'
    base_request.return_value = response

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _resana_session().get(URL)

    assert not _resana_messages(caplog)


def test_resana_http_logs_query_and_response(base_request, caplog):
    """A Resana GET logs its URL, query params, status, and response body."""
    response = _response(200)
    response.text = '{"folders":[]}'
    base_request.return_value = response

    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        _resana_session().get(URL, params={"page": 1, "itemsPerPage": 500})

    messages = _resana_messages(caplog)
    assert len(messages) == 1
    assert "GET" in messages[0]
    assert URL in messages[0]
    assert "page" in messages[0]
    assert "500" in messages[0]
    assert '{"folders":[]}' in messages[0]
    assert "status=200" in messages[0]


def test_resana_http_logs_the_url_without_its_query(base_request, caplog):
    """The debug line uses the same query-stripped URL as the info log."""
    response = _response(200)
    response.text = "ok"
    base_request.return_value = response

    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        _resana_session().get(f"{URL}?token=secret")

    messages = _resana_messages(caplog)
    assert URL in messages[0]
    assert "token=secret" not in messages[0]


def test_resana_debug_log_failure_does_not_fail_the_call(
    base_request, monkeypatch, caplog
):
    """A broken debug logger must not fail a call the portal already answered."""
    response = _response(200)
    response.text = "ok"
    base_request.return_value = response
    session = _resana_session()

    def _boom(*_args, **_kwargs):
        raise RuntimeError("log broke")

    monkeypatch.setattr(session.retry_logger, "debug", _boom)
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        assert session.get(URL) is response


def test_resana_debug_log_failure_keeps_the_request_error(
    base_request, monkeypatch, caplog
):
    """A broken debug logger must not replace the original request error."""
    base_request.side_effect = Timeout("read timed out")
    session = _resana_session()

    def _boom(*_args, **_kwargs):
        raise RuntimeError("log broke")

    monkeypatch.setattr(session.retry_logger, "debug", _boom)
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        with pytest.raises(Timeout):
            session.get(URL, retry=False)


def test_resana_http_does_not_read_the_body_at_info(base_request, caplog):
    """The response body is left unread when Resana debug logging is off."""

    class _Response:
        status_code = 200

        @property
        def text(self):
            raise AssertionError("body read")

    base_request.return_value = _Response()
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        assert _resana_session().get(URL).status_code == 200


def test_resana_http_logs_request_data(base_request, caplog):
    """A Resana POST logs its form data and JSON response."""
    response = _response(200)
    response.text = '{"success": true}'
    base_request.return_value = response

    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        _resana_session().post(URL, data={"allFolders": "true"}, retry=True)

    messages = _resana_messages(caplog)
    assert len(messages) == 1
    assert "allFolders" in messages[0]
    assert '{"success": true}' in messages[0]


def test_resana_streamed_download_does_not_read_response_text(base_request, caplog):
    """A streamed Resana download must not consume response.text."""
    response = MagicMock(spec=["status_code"])
    response.status_code = 200
    base_request.return_value = response

    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        _resana_session().get(URL, stream=True, retry=False)

    messages = _resana_messages(caplog)
    assert len(messages) == 1
    assert "<streamed>" in messages[0]


def test_resana_http_logs_the_error_when_the_call_raises(base_request, caplog):
    """A failed Resana attempt logs the error type instead of a response body."""
    base_request.side_effect = Timeout("read timed out")

    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        with pytest.raises(Timeout):
            _resana_session().get(URL, retry=False)

    messages = _resana_messages(caplog)
    assert len(messages) == 1
    assert "error=Timeout" in messages[0]


def test_non_resana_session_does_not_log_resana_http(base_request, caplog):
    """Drive and other services keep the existing http_request log only."""
    response = _response(200)
    response.text = "secret-body"
    base_request.return_value = response

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _session().get(URL)

    assert not _resana_messages(caplog)
    assert all("secret-body" not in record.getMessage() for record in caplog.records)
