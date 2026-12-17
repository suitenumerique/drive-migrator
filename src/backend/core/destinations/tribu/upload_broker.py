"""Client for upload-broker, which sends the archives to Tribu."""

import hashlib
import os
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

import requests
import structlog
from requests.exceptions import HTTPError

from core.destinations.drive.drive_backend import DriveUserTokenBackend
from core.menshen import TokenExchangeMixin
from core.retrying_session import RetryingSession

logger = structlog.get_logger(__name__)

# The complete call is slow: it builds the file and calls Tribu.
API_TIMEOUT = 60
# Each part is at least 64 MiB.
PART_TIMEOUT = (10, 600)
# Exchange again a little before the token expires.
EXPIRY_MARGIN = timedelta(seconds=10)


class UploadBrokerTokenBackend(TokenExchangeMixin):
    """Get an upload-broker token from Menshen.

    The token is exchanged when the migration starts and stored on the user.
    It is exchanged again when it expires.
    """

    exchanged_token_field = "upload_broker_exchanged_token"  # noqa: S105
    exchanged_token_expires_at_field = "upload_broker_exchanged_token_expires_at"  # noqa: S105
    token_exchange_audience_setting = "UPLOAD_BROKER_AUDIENCE"  # noqa: S105
    token_exchange_scope_setting = "UPLOAD_BROKER_SCOPE"  # noqa: S105
    token_exchange_label = "upload-broker (Menshen)"  # noqa: S105

    def __init__(self, user, session: RetryingSession):
        self._user = user
        self.session = session
        self._load_exchanged_token()

    def _get_subject_token(self) -> str:
        # Refreshes, and stores, the ProConnect token when it has expired.
        return DriveUserTokenBackend(self._user).get_token()

    def get_token(self) -> str:
        """Return a valid exchanged token."""
        if (
            self._access_token is None
            or self._token_expires_at is None
            or timezone.now() >= self._token_expires_at - EXPIRY_MARGIN
        ):
            self._refresh()
        return self._access_token


def exchange_upload_broker_token(user) -> None:
    """Exchange the user's upload-broker token now, and store it."""
    UploadBrokerTokenBackend(user, RetryingSession("UPLOAD_BROKER", logger)).exchange()


def file_md5(path: str) -> str:
    """Return the MD5 checksum of a file. Tribu checks it after the download."""
    with open(path, "rb") as file:
        return hashlib.file_digest(
            file, lambda: hashlib.md5(usedforsecurity=False)
        ).hexdigest()


def _is_already_queued(error: HTTPError) -> bool:
    response = error.response
    if response is None or response.status_code != 409:
        return False

    try:
        body = response.json()
    except ValueError:
        return False

    return isinstance(body, dict) and body.get("detail") == "already_queued"


class UploadBrokerClient:
    """Send an archive to upload-broker for a user, part by part."""

    def __init__(self, user):
        self.session = RetryingSession("UPLOAD_BROKER", logger)
        self._tokens = UploadBrokerTokenBackend(user, self.session)

    def _post(self, path: str, payload: dict) -> requests.Response:
        response = self.session.post(
            f"{settings.UPLOAD_BROKER_URL.rstrip('/')}/uploads{path}",
            json=payload,
            headers={"Authorization": f"Bearer {self._tokens.get_token()}"},
            timeout=API_TIMEOUT,
        )
        response.raise_for_status()
        return response

    def upload(self, path: str, source_id: str, title: str, owner: dict) -> None:
        """Send the file, then ask upload-broker to send it to Tribu."""
        opened = self._post(
            "",
            {
                "source_id": source_id,
                "size": os.path.getsize(path),
                "md5": file_md5(path),
                "title": title,
                "owner": owner,
            },
        ).json()
        logger.info(
            "upload-broker: sending %s in %s parts", source_id, len(opened["parts"])
        )
        parts = self._send_parts(path, opened["part_size"], opened["parts"])
        try:
            self._post("/complete", {"ticket": opened["ticket"], "parts": parts})
        except HTTPError as error:
            if not _is_already_queued(error):
                raise

            logger.info("upload-broker: %s is already in the Tribu queue", source_id)

    def _send_parts(self, path: str, part_size: int, urls: list[dict]) -> list[dict]:
        sent = []
        with open(path, "rb") as file:
            for part in urls:
                response = self.session.put(
                    part["url"], data=file.read(part_size), timeout=PART_TIMEOUT
                )
                response.raise_for_status()
                sent.append(
                    {"number": part["number"], "etag": response.headers["ETag"]}
                )

        return sent
