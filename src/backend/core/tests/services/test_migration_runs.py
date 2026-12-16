"""Starting a migration run."""

from django.core.exceptions import ValidationError

import pytest

from core import factories
from core.models import MigrationRun, Token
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


def test_starting_a_run_keeps_the_credentials_of_the_last_logins():
    """The run uses the user's last Resana and Drive logins, whatever comes next."""
    user = factories.UserFactory()
    factories.TokenFactory(user=user, backend=Token.Backend.RESANA)
    resana = factories.TokenFactory(user=user, backend=Token.Backend.RESANA)
    drive = factories.TokenFactory(user=user, backend=Token.Backend.DRIVE)
    factories.TokenFactory(backend=Token.Backend.RESANA)
    workspace = factories.WorkspaceFactory(source_type="resana")

    run = start_migration_run(workspace, "drive", user=user)

    assert run.source_token == resana
    assert run.destination_token == drive


def test_starting_a_run_keeps_no_credential_it_does_not_use():
    """Neither a source nor a destination other than Resana and Drive."""
    user = factories.UserFactory()
    factories.TokenFactory(user=user, backend=Token.Backend.RESANA)
    factories.TokenFactory(user=user, backend=Token.Backend.DRIVE)
    workspace = factories.WorkspaceFactory(source_type="filesystem")

    run = start_migration_run(workspace, "archive", user=user)

    assert run.source_token is None
    assert run.destination_token is None


def test_a_drive_run_keeps_the_token_exchanged_at_launch(settings):
    """With token exchange, the run writes with the last exchanged token."""
    settings.DRIVE_AUTH_MODE = "user_exchanged_token"
    user = factories.UserFactory()
    factories.TokenFactory(user=user, backend=Token.Backend.DRIVE)
    exchanged = factories.TokenFactory(user=user, backend=Token.Backend.DRIVE_EXCHANGED)

    run = start_migration_run(factories.WorkspaceFactory(), "drive", user=user)

    assert run.destination_token == exchanged
