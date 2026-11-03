"""Tribu destination settings."""

from configurations import values


class TribuMixin:
    """upload-broker, which sends the archives to Tribu, and the Tribu link."""

    # Its tokens come from Menshen, with the MENSHEN_CLIENT_* credentials.
    UPLOAD_BROKER_URL = values.Value(
        "", environ_name="UPLOAD_BROKER_URL", environ_prefix=None
    )
    UPLOAD_BROKER_AUDIENCE = values.Value(
        "", environ_name="UPLOAD_BROKER_AUDIENCE", environ_prefix=None
    )
    UPLOAD_BROKER_SCOPE = values.Value(
        "", environ_name="UPLOAD_BROKER_SCOPE", environ_prefix=None
    )
    # Retries of the upload-broker and Menshen calls. Only the Menshen
    # exchange is retried: sending a part or the upload again is not safe yet.
    UPLOAD_BROKER_RETRY_MAX_ATTEMPTS = values.IntegerValue(
        3, environ_name="UPLOAD_BROKER_RETRY_MAX_ATTEMPTS", environ_prefix=None
    )
    UPLOAD_BROKER_RETRY_WAIT_MULTIPLIER = values.IntegerValue(
        2, environ_name="UPLOAD_BROKER_RETRY_WAIT_MULTIPLIER", environ_prefix=None
    )
    UPLOAD_BROKER_RETRY_WAIT_MIN = values.IntegerValue(
        2, environ_name="UPLOAD_BROKER_RETRY_WAIT_MIN", environ_prefix=None
    )
    # Tribu link shown at the end of a migration. No link when empty.
    TRIBU_FRONTEND_URL = values.Value(
        "", environ_name="TRIBU_FRONTEND_URL", environ_prefix=None
    )
