"""Log the tokens a migration relies on, to diagnose expired sessions."""

from core.destinations.drive.drive_backend import (
    DriveAuthMode,
    describe_drive_tokens,
    get_drive_auth_mode,
    uses_user_identity,
)
from core.sources.resana.token_manager import ResanaTokenManager


def log_token_status(  # noqa: PLR0913  # pylint: disable=too-many-arguments
    logger, context: str, user, *, resana: bool, drive: bool, run=None
):
    """Log the state and lifetime of the user's tokens for each service used:
    the Resana source, and Drive when it authenticates with the user's tokens.
    Those of run when given, else those of the user's last logins.
    Never raises: a log must not fail the migration it documents."""
    source_token = run.resana_credential() if run else None
    destination_token = run.drive_credential() if run else None
    services = []
    if resana:
        services.append(
            (
                "Resana",
                lambda: ResanaTokenManager(user, source_token).describe_tokens(),
            )
        )
    if drive and uses_user_identity():
        service = (
            "Drive (Menshen)"
            if get_drive_auth_mode() == DriveAuthMode.USER_EXCHANGED_TOKEN
            else "Drive (ProConnect)"
        )
        services.append(
            (service, lambda: describe_drive_tokens(user, destination_token))
        )
    for service, describe in services:
        try:
            logger.info("%s: %s", context, describe())
        except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            # The error's message could carry token data: only its type is logged.
            logger.warning(
                "%s: unable to describe the %s tokens of user %s (%s)",
                context,
                service,
                user.id,
                type(error).__name__,
            )
