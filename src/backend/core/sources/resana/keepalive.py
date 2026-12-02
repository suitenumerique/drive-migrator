"""Keep the Resana sessions alive while the migrations using them wait or run.

Keycloak ends an offline session left unused for its idle timeout (1 h for the
DINUM client). A migration queued behind another one, or uploading to its
destination without calling Resana, would find its token dead when it needs it.
Run every 15 minutes, less than OFFLINE_REFRESH_BUFFER_SECONDS, so that each
offline token is seen at least once in its refresh window.
"""

from typing import Final

from django.db.models import QuerySet

import structlog
from celery import states

from core.models import User
from core.sources.resana.token_manager import ResanaTokenExpired, ResanaTokenManager

logger = structlog.get_logger(__name__)

ACTIVE_TASK_STATES: Final[tuple[str, ...]] = (states.PENDING, states.STARTED)


def users_with_active_resana_migration() -> QuerySet[User]:
    """Users holding an offline token with a Resana migration queued or running."""
    return (
        User.objects.filter(
            extrataskinfo__workspace__source_type="resana",
            extrataskinfo__task_result__status__in=ACTIVE_TASK_STATES,
        )
        .exclude(resana_refresh_token="")
        .distinct()
    )


def keep_resana_sessions_alive() -> None:
    """Refresh the offline tokens close to their idle deadline.

    get_valid_token only calls Keycloak when the offline token nears its idle
    deadline, or the access token its expiry, and serializes with the migrations
    refreshing the same user. A failure is logged and does not stop the other users.
    """
    users = users_with_active_resana_migration()
    # The token manager logs the refreshes and their failures.
    logger.info("resana_sessions_keepalive", users=len(users))
    for user in users:
        try:
            ResanaTokenManager(user).get_valid_token()
        except ResanaTokenExpired:
            logger.warning("resana_session_expired", user_id=str(user.id))
        except Exception:  # pylint: disable=broad-exception-caught
            # One user's failure must not leave the others' sessions to die.
            logger.exception("resana_session_keepalive_failed", user_id=str(user.id))
