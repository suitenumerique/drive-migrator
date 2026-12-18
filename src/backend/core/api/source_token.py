"""Check of the Resana source token before a view queues work on it."""

import structlog
from requests.exceptions import RequestException

from core.api import APIException
from core.sources.resana.token_manager import ResanaTokenExpired, ResanaTokenManager

logger = structlog.get_logger(__name__)


def ensure_resana_source_token(user) -> None:
    """Make sure the user's Resana session can be used or renewed.

    Answers ResanaTokenRequired when the user must log in to Resana again,
    and SourceUnavailable when the Resana auth service cannot be reached.
    """
    try:
        ResanaTokenManager(user).ensure_offline_token()
    except ResanaTokenExpired as exc:
        logger.info("resana_source_token_expired", user_id=str(user.id))
        raise APIException("ResanaTokenRequired") from exc
    except RequestException as exc:
        logger.warning(
            "resana_source_token_unverifiable",
            user_id=str(user.id),
            error=type(exc).__name__,
        )
        raise APIException("SourceUnavailable") from exc
