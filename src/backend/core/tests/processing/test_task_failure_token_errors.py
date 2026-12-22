"""A run that failed on an expired token, before any Drive folder was created,
is cleared so that the user can relaunch it once logged in again."""

# pylint: disable=redefined-outer-name  # pytest fixtures intentionally shadow outer names

from unittest.mock import MagicMock

import pytest

from core import factories
from core.api.views.workspaces_process import WorkspacesProcessAPIView
from core.backends.destination import DestinationRegistry
from core.backends.source import SourceManager
from core.destinations.drive.backend import DriveDestinationBackend
from core.destinations.drive.drive_backend import DriveFolderDeleted, DriveTokenExpired
from core.models import FeatureFlag, MigrationRun, Workspace
from core.processing import tasks
from core.processing.tasks import (
    FailureReason,
    get_retryable_failure_reason,
)
from core.processing.tasks import task_failure as task_failure_handler
from core.sources.resana.token_manager import ResanaTokenExpired

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def posthog_capture(monkeypatch):
    """No analytics sent nor local folder to clean up."""
    capture = MagicMock()
    monkeypatch.setattr(tasks, "posthog_capture", capture)
    monkeypatch.setattr(tasks, "cleanup_workspace_dir", MagicMock())
    return capture


@pytest.fixture()
def extra_task():
    """A run of a workspace to Drive, still in progress, with file errors."""
    starter = factories.UserFactory(email="starter@example.com")
    workspace = factories.WorkspaceFactory()
    starter.workspaces.add(workspace)
    run = factories.MigrationRunFactory(
        workspace=workspace,
        user=starter,
        status=MigrationRun.Status.PROCESSING,
        download_errors=[{"id": "1", "name": "a", "path": "a.txt", "error": "x"}],
        upload_errors=[{"destination": "drive", "path": "b.txt", "error": "y"}],
    )
    return factories.ExtraTaskInfoFactory(
        workspace=workspace, user=starter, migration_run=run
    )


def _fail(extra_task, exception):
    sender = MagicMock()
    sender.request.id = extra_task.task_result.task_id
    task_failure_handler(sender=sender, exception=exception)
    extra_task.migration_run.refresh_from_db()
    return extra_task.migration_run


@pytest.mark.parametrize(
    "exception,reason",
    [
        (ResanaTokenExpired(), FailureReason.RESANA_TOKEN_ERROR),
        (DriveTokenExpired(), FailureReason.DRIVE_TOKEN_ERROR),
        (RuntimeError(), None),
        (None, None),
    ],
)
def test_retryable_failure_reason_without_drive_folder(exception, reason):
    """Only an expired Resana or Drive token is a failure the user can fix."""
    assert get_retryable_failure_reason(exception, MigrationRun()) == reason


@pytest.mark.parametrize("exception", [ResanaTokenExpired(), DriveTokenExpired()])
def test_retryable_failure_reason_is_none_once_a_drive_folder_exists(exception):
    """Relaunching after a Drive folder was created would duplicate it."""
    run = MigrationRun(destination_metadata={"workspace_id": "root"})

    assert get_retryable_failure_reason(exception, run) is None


@pytest.mark.parametrize("exception", [ResanaTokenExpired(), DriveTokenExpired()])
def test_token_error_clears_the_run(extra_task, exception):
    """The workspace is back to never migrated. The run, its starter and its
    errors are kept as history for support."""
    run = _fail(extra_task, exception)

    assert run.status == MigrationRun.Status.CLEARED
    assert run.user == extra_task.user
    assert len(run.download_errors) == 1
    assert run.workspace.current_migration_run() is None


@pytest.mark.parametrize(
    "exception,label",
    [
        (ResanaTokenExpired(), lambda: SourceManager().get_backend().label),
        (DriveTokenExpired(), lambda: DestinationRegistry.get("drive").label),
    ],
)
def test_token_error_asks_to_log_in_again_to_the_service(
    extra_task, exception, label, mailoutbox
):
    """The mail names the service to log in to again, with no failed files CSV."""
    _fail(extra_task, exception)

    assert len(mailoutbox) == 1
    sent = mailoutbox[0]
    assert sent.to == ["starter@example.com"]
    assert sent.subject.startswith(f"Reconnectez-vous à {label()}")
    for body in (sent.body, sent.alternatives[0][0]):
        assert "relancez la migration de cet espace" in body
    assert sent.attachments == []


def test_token_error_clear_keeps_what_a_sync_changed_meanwhile(extra_task, monkeypatch):
    """The clear saves only the run's status: a title renamed by a sync while
    the local folder was being cleaned up stays."""

    def sync_during_cleanup(workspace):
        Workspace.objects.filter(pk=workspace.pk).update(title="Renamed by sync")

    monkeypatch.setattr(tasks, "cleanup_workspace_dir", sync_during_cleanup)

    run = _fail(extra_task, ResanaTokenExpired())

    run.workspace.refresh_from_db()
    assert run.workspace.title == "Renamed by sync"
    assert run.status == MigrationRun.Status.CLEARED


def test_token_error_lets_the_user_relaunch_the_migration(extra_task, monkeypatch):
    """A new launch is accepted, where a failed workspace is refused."""
    push = MagicMock()
    monkeypatch.setattr("core.api.views.workspaces_process.push_workspace_task", push)
    monkeypatch.setattr(
        "core.api.views.workspaces_process.posthog_capture", MagicMock()
    )
    workspace = _fail(extra_task, ResanaTokenExpired()).workspace

    WorkspacesProcessAPIView().create_export(extra_task.user, workspace, "drive")

    relaunched = workspace.current_migration_run()
    push.assert_called_once_with(relaunched)
    assert relaunched.status == MigrationRun.Status.PENDING


def test_token_error_after_the_drive_folder_was_created_fails_the_run(
    extra_task, mailoutbox
):
    """Once on Drive, the run fails as any other and sends the fail mail."""
    run = extra_task.migration_run
    run.destination_metadata = {"workspace_id": "root"}
    run.save()

    run = _fail(extra_task, DriveTokenExpired())

    assert run.status == MigrationRun.Status.FAILURE
    assert len(mailoutbox) == 1
    assert "échoué" in mailoutbox[0].subject


def test_other_failure_keeps_the_run_failed(extra_task):
    run = _fail(extra_task, RuntimeError("boom"))

    assert run.status == MigrationRun.Status.FAILURE
    assert len(run.download_errors) == 1


@pytest.mark.parametrize(
    "status", [MigrationRun.Status.SUCCESS, MigrationRun.Status.CLEARED]
)
@pytest.mark.parametrize("exception", [RuntimeError("boom"), ResanaTokenExpired()])
def test_failure_of_a_run_no_longer_in_progress_sends_nothing(  # pylint: disable=too-many-arguments
    extra_task, status, exception, mailoutbox, posthog_capture
):
    """A task failing once its run succeeded (its user already told), or was
    cleared by an admin, leaves the run as is: no mail, no failure event."""
    MigrationRun.objects.filter(id=extra_task.migration_run_id).update(status=status)

    run = _fail(extra_task, exception)

    assert run.status == status
    assert mailoutbox == []
    posthog_capture.assert_not_called()


def test_token_error_is_logged(extra_task, console_logs):
    """Failure and clear are logged with their reason."""
    _fail(extra_task, ResanaTokenExpired())

    events = {log["event"]: log for log in console_logs}
    assert events["migration_failed"]["failure_reason"] == "resana_token_error"
    assert events["migration_failed"]["exception_type"] == "ResanaTokenExpired"
    assert events["migration_failed"]["has_drive_folder"] is False
    assert events["migration_run_cleared_for_retry"]["failure_reason"] == (
        "resana_token_error"
    )


def test_token_error_is_captured_with_its_reason(extra_task, posthog_capture):
    _fail(extra_task, DriveTokenExpired())

    properties = posthog_capture.call_args.args[2]
    assert properties["failure_reason"] == "drive_token_error"
    assert properties["download_errors_count"] == 1
    # Counted after the clear: the workspace is back to not migrated.
    assert properties["$set"]["workspaces_not_migrated"] == 1


def test_root_folder_id_is_saved_before_the_upload(monkeypatch, tmp_path, settings):
    """A run that fails during the upload still knows it left a folder on Drive."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = MagicMock()
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.create_file_item.side_effect = RuntimeError("upload failed")
    monkeypatch.setattr(
        "core.destinations.drive.backend.DriveServiceAccountBackend",
        lambda: mock_backend,
    )
    workspace = MagicMock(spec=Workspace)
    workspace.title = "My Workspace"
    workspace.members = []
    run = MagicMock(spec=MigrationRun)
    run.workspace = workspace
    run.destination_metadata = {}
    monkeypatch.setattr(
        "core.destinations.drive.backend.RejectedFilesArchive", MagicMock()
    )
    monkeypatch.setattr(DriveDestinationBackend, "_track", lambda *a, **kw: None)
    (tmp_path / "a.txt").write_text("a")

    with pytest.raises(RuntimeError):
        DriveDestinationBackend().export(run, str(tmp_path))

    assert run.destination_metadata == {"workspace_id": "root-uuid"}
    run.save.assert_called_once_with(
        update_fields=["destination_metadata", "updated_at"]
    )


def test_deleted_drive_folder_clears_the_resumed_runs(extra_task, mailoutbox):
    """Nothing is left to resume: the runs are cleared so the workspace can be
    migrated anew, and the fail mail does not offer to resume."""
    FeatureFlag.objects.filter(name=FeatureFlag.Name.RESUME_FAILED_MIGRATIONS).update(
        is_active=True
    )
    run = extra_task.migration_run
    first = factories.MigrationRunFactory(
        workspace=run.workspace, user=run.user, status=MigrationRun.Status.FAILURE
    )
    run.resumed_from = first
    run.save()

    _fail(extra_task, DriveFolderDeleted())

    first.refresh_from_db()
    assert {run.status, first.status} == {MigrationRun.Status.CLEARED}
    assert run.workspace.current_migration_run() is None
    for body in (mailoutbox[0].body, mailoutbox[0].alternatives[0][0]):
        assert "Reprendre" not in body


@pytest.mark.parametrize("enabled", [True, False])
def test_fail_mail_tells_the_migration_can_be_resumed_when_enabled(
    extra_task, mailoutbox, enabled
):
    """A failed Drive run is resumable: the fail mail says so, once the flag is
    enabled."""
    FeatureFlag.objects.filter(name=FeatureFlag.Name.RESUME_FAILED_MIGRATIONS).update(
        is_active=enabled
    )
    run = extra_task.migration_run
    run.destination_metadata = {"workspace_id": "root"}
    run.save()

    _fail(extra_task, RuntimeError("boom"))

    for body in (mailoutbox[0].body, mailoutbox[0].alternatives[0][0]):
        assert ("Reprendre" in body) is enabled
