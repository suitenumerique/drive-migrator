"""Starting a migration run."""

from django.core.exceptions import ValidationError

import pytest

from core import factories
from core.models import MigrationRun
from core.services.migration_runs import start_migration_run

pytestmark = pytest.mark.django_db


def test_starting_a_run_records_who_started_it_and_where():
    """The run starts PENDING, with its user and its destination."""
    workspace = factories.WorkspaceFactory()
    user = factories.UserFactory()
    run = start_migration_run(workspace, "drive", user=user)
    assert run.status == MigrationRun.Status.PENDING
    assert run.user == user
    assert run.destination == "drive"


def test_a_migrated_workspace_is_not_started_again():
    """Starting again needs force, and keeps the succeeded run."""
    succeeded = factories.MigrationRunFactory(status=MigrationRun.Status.SUCCESS)
    workspace = succeeded.workspace

    with pytest.raises(ValidationError, match="already migrated"):
        start_migration_run(workspace, "drive")

    forced = start_migration_run(workspace, "drive", force=True)
    succeeded.refresh_from_db()
    assert succeeded.status == MigrationRun.Status.SUCCESS
    assert workspace.current_migration_run() == forced


def test_a_failed_workspace_can_be_started_again():
    """Only a success needs force."""
    failed = factories.MigrationRunFactory(status=MigrationRun.Status.FAILURE)
    retry = start_migration_run(failed.workspace, "drive")
    assert failed.workspace.current_migration_run() == retry


def test_starting_while_a_run_is_in_progress_is_refused():
    """Even forced, a second run cannot start beside one in progress."""
    running = factories.MigrationRunFactory(status=MigrationRun.Status.PROCESSING)
    with pytest.raises(ValidationError, match="already in progress"):
        start_migration_run(running.workspace, "drive", force=True)
