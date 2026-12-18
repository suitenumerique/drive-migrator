"""Services on migration runs."""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

import structlog

from core.destinations.drive.drive_backend import DriveAuthMode, get_drive_auth_mode
from core.models import MigrationRun, Token

logger = structlog.get_logger(__name__)


def start_migration_run(  # pylint: disable=too-many-arguments
    workspace, destination, user=None, force=False, resumed_from=None
):
    """Create the PENDING run of a workspace towards destination, with the
    credentials of the user's last logins on the source and the destination.

    A workspace already migrated is not migrated again unless force is
    set: its succeeded runs stay as history either way.

    Raises ValidationError when the workspace was already migrated and
    force is not set, when a run is in progress, or when resumed_from is
    not a failed run of the workspace and destination. Two starts racing
    past the validation get IntegrityError instead: callers handle both.
    """
    if (
        not force
        and MigrationRun.objects.succeeded().filter(workspace=workspace).exists()
    ):
        logger.info(
            "migration_run_refused_already_migrated",
            workspace_id=str(workspace.pk),
            destination=destination,
        )
        raise ValidationError(
            _("This workspace was already migrated."), code="already_migrated"
        )
    run = MigrationRun.objects.create(
        workspace=workspace,
        user=user,
        destination=destination,
        status=MigrationRun.Status.PENDING,
        resumed_from=resumed_from,
        # The credentials of the user's last logins: the run keeps using
        # them, whatever login comes next.
        source_token=(
            Token.objects.latest_for(user, Token.Backend.RESANA)
            if user is not None and workspace.source_type == Token.Backend.RESANA
            else None
        ),
        destination_token=(
            Token.objects.latest_for(user, _drive_token_backend())
            if user is not None and destination == Token.Backend.DRIVE
            else None
        ),
    )
    logger.info(
        "migration_run_started",
        migration_run_id=str(run.pk),
        workspace_id=str(workspace.pk),
        destination=destination,
        user_id=str(user.pk) if user else None,
        force=force,
    )
    return run


def _drive_token_backend() -> str:
    """The Token a Drive run writes with: the one exchanged with Menshen at
    launch in that mode, else the ProConnect login."""
    if get_drive_auth_mode() == DriveAuthMode.USER_EXCHANGED_TOKEN:
        return Token.Backend.DRIVE_EXCHANGED
    return Token.Backend.DRIVE
