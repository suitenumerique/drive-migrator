"""A run that failed on an expired token, before any Drive folder was created,
is reset so that the user can relaunch it once logged in again."""

# pylint: disable=redefined-outer-name  # pytest fixtures intentionally shadow outer names

from unittest.mock import MagicMock

import pytest

from core import factories
from core.api.views.workspaces_process import WorkspacesProcessAPIView
from core.backends.destination import DestinationRegistry
from core.backends.source import SourceManager
from core.destinations.drive.backend import DriveDestinationBackend
from core.destinations.drive.drive_backend import DriveTokenExpired
from core.models import Workspace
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
    """A run of a workspace to Drive, still pending, with file errors."""
    starter = factories.UserFactory(email="starter@example.com")
    workspace = factories.WorkspaceFactory(
        migration_user=starter,
        destination_statuses={"drive": Workspace.Status.PENDING},
        status=Workspace.Status.PENDING,
        download_errors=[{"id": "1", "name": "a", "path": "a.txt", "error": "x"}],
        upload_errors=[{"destination": "drive", "path": "b.txt", "error": "y"}],
    )
    starter.workspaces.add(workspace)
    return factories.ExtraTaskInfoFactory(workspace=workspace, user=starter)


def _fail(extra_task, exception):
    sender = MagicMock()
    sender.request.id = extra_task.task_result.task_id
    task_failure_handler(sender=sender, exception=exception)
    extra_task.workspace.refresh_from_db()
    return extra_task.workspace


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
    assert get_retryable_failure_reason(exception, Workspace()) == reason


@pytest.mark.parametrize("exception", [ResanaTokenExpired(), DriveTokenExpired()])
def test_retryable_failure_reason_is_none_once_a_drive_folder_exists(exception):
    """Relaunching after a Drive folder was created would duplicate it."""
    workspace = Workspace(destination_metadata={"drive": {"workspace_id": "root"}})

    assert get_retryable_failure_reason(exception, workspace) is None


@pytest.mark.parametrize("exception", [ResanaTokenExpired(), DriveTokenExpired()])
def test_token_error_resets_the_workspace(extra_task, exception):
    """The workspace is back to never migrated: no status nor errors. The
    starter is kept for support."""
    workspace = _fail(extra_task, exception)

    assert workspace.status == Workspace.Status.NONE
    assert workspace.destination_statuses == {"drive": Workspace.Status.NONE}
    assert workspace.migration_user == extra_task.user
    assert workspace.download_errors == []
    assert workspace.upload_errors == []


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


def test_token_error_reset_keeps_what_a_sync_changed_meanwhile(extra_task, monkeypatch):
    """The reset saves only its fields: a title renamed by a sync while the
    local folder was being cleaned up stays."""

    def sync_during_cleanup(workspace):
        Workspace.objects.filter(pk=workspace.pk).update(title="Renamed by sync")

    monkeypatch.setattr(tasks, "cleanup_workspace_dir", sync_during_cleanup)

    workspace = _fail(extra_task, ResanaTokenExpired())

    assert workspace.title == "Renamed by sync"
    assert workspace.status == Workspace.Status.NONE


def test_token_error_lets_the_user_relaunch_the_migration(extra_task, monkeypatch):
    """A new launch is accepted, where a failed workspace is refused."""
    push = MagicMock()
    monkeypatch.setattr("core.api.views.workspaces_process.push_workspace_task", push)
    monkeypatch.setattr(
        "core.api.views.workspaces_process.posthog_capture", MagicMock()
    )
    workspace = _fail(extra_task, ResanaTokenExpired())

    WorkspacesProcessAPIView().create_export(extra_task.user, workspace, ["drive"])

    push.assert_called_once_with(workspace, extra_task.user)
    assert workspace.get_destination_status("drive") == Workspace.Status.PENDING


def test_token_error_after_the_drive_folder_was_created_fails_the_run(
    extra_task, mailoutbox
):
    """Once on Drive, the run fails as any other and sends the fail mail."""
    workspace = extra_task.workspace
    workspace.destination_metadata = {"drive": {"workspace_id": "root"}}
    workspace.save()

    workspace = _fail(extra_task, DriveTokenExpired())

    assert workspace.status == Workspace.Status.FAILURE
    assert workspace.migration_user == extra_task.user
    assert len(mailoutbox) == 1
    assert "échoué" in mailoutbox[0].subject


def test_other_failure_keeps_the_run_failed(extra_task):
    workspace = _fail(extra_task, RuntimeError("boom"))

    assert workspace.status == Workspace.Status.FAILURE
    assert len(workspace.download_errors) == 1


def test_token_error_is_logged(extra_task, console_logs):
    """Failure and reset are logged with their reason."""
    _fail(extra_task, ResanaTokenExpired())

    events = {log["event"]: log for log in console_logs}
    assert events["migration_failed"]["failure_reason"] == "resana_token_error"
    assert events["migration_failed"]["exception_type"] == "ResanaTokenExpired"
    assert events["migration_failed"]["has_drive_folder"] is False
    assert events["workspace_reset_for_retry"]["destinations"] == ["drive"]


def test_token_error_is_captured_with_its_reason(extra_task, posthog_capture):
    _fail(extra_task, DriveTokenExpired())

    properties = posthog_capture.call_args.args[2]
    assert properties["failure_reason"] == "drive_token_error"
    # Read before the reset, which clears the file errors.
    assert properties["download_errors_count"] == 1
    # Counted after the reset: the workspace is back to not migrated.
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
    monkeypatch.setattr(
        "core.destinations.drive.backend.RejectedFilesArchive", MagicMock()
    )
    (tmp_path / "a.txt").write_text("a")

    with pytest.raises(RuntimeError):
        DriveDestinationBackend().export(workspace, MagicMock(), str(tmp_path))

    workspace.save.assert_called_once_with(update_fields=["destination_metadata"])
