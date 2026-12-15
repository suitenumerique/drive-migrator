"""Keep the Resana sessions alive while the migrations using them wait or run.

Keycloak ends an offline session left unused for its idle timeout (1 h for the
DINUM client). A migration queued behind another one, or uploading to its
destination without calling Resana, would find its token dead when it needs it.
Run every 15 minutes, less than OFFLINE_REFRESH_BUFFER_SECONDS, so that each
offline token is seen at least once in its refresh window.
"""

from django.db import models
from django.db.models import QuerySet

import structlog

from core.models import MigrationRun, Token
from core.sources.resana.token_manager import ResanaTokenExpired, ResanaTokenManager

logger = structlog.get_logger(__name__)


def tokens_of_active_resana_migrations() -> QuerySet[Token]:
    """Resana credentials holding an offline token, used by a run queued or running."""
    in_progress = MigrationRun.objects.in_progress()
    return (
        Token.objects.filter(backend=Token.Backend.RESANA)
        .filter(
            models.Q(source_migration_runs__in=in_progress)
            | models.Q(destination_migration_runs__in=in_progress)
        )
        .exclude(refresh_token="")
        .select_related("user")
        .distinct()
    )


def keep_resana_sessions_alive() -> None:
    """Refresh the offline tokens close to their idle deadline.

    get_valid_token only calls Keycloak when the offline token nears its idle
    deadline, or the access token its expiry, and serializes with the migrations
    refreshing the same credential. A failure is logged and does not stop the
    other credentials.
    """
    tokens = tokens_of_active_resana_migrations()
    # The token manager logs the refreshes and their failures.
    logger.info("resana_sessions_keepalive", tokens=len(tokens))
    for token in tokens:
        try:
            ResanaTokenManager(token.user, token).get_valid_token()
        except ResanaTokenExpired:
            logger.warning(
                "resana_session_expired",
                user_id=str(token.user_id),
                token_id=str(token.id),
            )
        except Exception:  # pylint: disable=broad-exception-caught
            # One credential's failure must not leave the others' sessions to die.
            logger.exception(
                "resana_session_keepalive_failed",
                user_id=str(token.user_id),
                token_id=str(token.id),
            )
