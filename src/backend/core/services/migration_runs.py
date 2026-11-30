"""Services on migration runs."""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

import structlog

from core.models import MigrationRun

logger = structlog.get_logger(__name__)


def start_migration_run(workspace, destination, user=None, force=False):
    """Create the PENDING run of a workspace towards destination.

    A workspace already migrated is not migrated again unless force is
    set: its succeeded runs stay as history either way.

    Raises ValidationError when the workspace was already migrated and
    force is not set, or when a run is in progress. Two starts racing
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
