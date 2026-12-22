"""Tests for the generic export Celery task."""

# pylint: disable=redefined-outer-name  # pytest fixtures intentionally shadow outer names

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

from django.utils import timezone

import pytest
from django_celery_results.models import TaskResult
from structlog.testing import capture_logs

from core import factories
from core.backends.source import SourceFile, SourceFolder
from core.models import ExtraTaskInfo, MigrationRun, User, Workspace
from core.processing.tasks import (
    _get_run,
    cleanup_workspace_dir,
    create_task_result_on_publish,
    debug_folder,
    export,
    list_work_dir,
    list_workspace_dir,
)
from core.processing.tasks import (
    task_failure as task_failure_handler,
)
from core.processing.tasks import (
    task_success as task_success_handler,
)
from core.sources.resana.token_manager import ResanaTokenExpired


@pytest.fixture(autouse=True)
def work_directory(settings, tmp_path):
    """Keep export task filesystem operations inside a temporary directory."""
    settings.APP_WORK_DIR = str(tmp_path)


@pytest.fixture()
def workspace():
    ws = MagicMock(spec=Workspace)
    ws.id = "ws-1"
    ws.title = "My Workspace"
    ws.is_file_integrity_tracked = False
    return ws


@pytest.fixture()
def user():
    u = MagicMock(spec=User)
    u.id = "user-1"
    return u


@pytest.fixture()
def run(workspace, user):
    """The Drive run the export task migrates."""
    migration_run = MagicMock(spec=MigrationRun)
    migration_run.id = "run-1"
    migration_run.workspace = workspace
    migration_run.user = user
    migration_run.destination = "drive"
    migration_run.is_truncated = False
    migration_run.download_errors = []
    migration_run.upload_errors = []
    migration_run.destination_metadata = {}
    return migration_run


@pytest.fixture(autouse=True)
def clear_previous_runs():
    """The zips of earlier runs are looked up in the database: not here."""
    with patch(
        "core.processing.tasks.RejectedFilesArchive.clear_previous_runs"
    ) as mock_clear:
        yield mock_clear


EXPORT_DATA = {"migration_run": {"id": "run-1"}}


def _run_export(run, dest_backend=None, source_folder=None):
    """Helper: run the export task with standard mocks in place."""
    if source_folder is None:
        source_folder = SourceFolder(name="root")

    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_source_manager_cls,
        patch("core.processing.tasks.FolderCreator") as mock_folder_creator_cls,
        patch("core.processing.tasks.DestinationRegistry") as mock_dest_registry,
    ):
        mock_source_backend = (
            mock_source_manager_cls.return_value.get_backend.return_value
        )
        mock_source_backend.get_workspace_structure.return_value = source_folder
        mock_folder_creator_cls.return_value.create_folder.return_value = "/tmp/ws-1"
        if dest_backend is not None:
            mock_dest_registry.get.return_value = dest_backend

        export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

        return (
            mock_source_backend,
            mock_folder_creator_cls.return_value,
            mock_dest_registry,
        )


@pytest.mark.django_db
def test_export_loads_the_run_and_marks_it_processing():
    """export() loads the run named in its data and sets it PROCESSING."""
    run = factories.MigrationRunFactory()
    with (
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator") as mock_fc,
        patch("core.processing.tasks.DestinationRegistry") as mock_dr,
        patch("core.processing.tasks.IntegrityTracker"),
        patch("core.processing.tasks.log_token_status"),
    ):
        source_backend = mock_sm.return_value.get_backend.return_value
        source_backend.get_workspace_structure.return_value = SourceFolder(name="root")
        mock_fc.return_value.create_folder.return_value = "/tmp/ws-1"
        mock_fc.return_value.failed_files = []

        export({"migration_run": {"id": str(run.id)}})  # pylint: disable=no-value-for-parameter

    source_backend.begin_export.assert_called_once_with(run)
    mock_dr.get.assert_called_once_with("drive")
    mock_dr.get.return_value.export.assert_called_once_with(
        run, "/tmp/ws-1", source_ids={}
    )
    run.refresh_from_db()
    assert run.status == MigrationRun.Status.PROCESSING


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status", [MigrationRun.Status.CLEARED, MigrationRun.Status.PROCESSING]
)
def test_export_leaves_a_run_no_longer_pending(status, monkeypatch):
    """A run cleared, or already started, while its task waited is not migrated."""
    run = factories.MigrationRunFactory(status=status)
    begun = []
    source = SimpleNamespace(begin_export=begun.append)
    monkeypatch.setattr(
        "core.processing.tasks.SourceManager",
        lambda: SimpleNamespace(get_backend=lambda: source),
    )

    with capture_logs() as logs:
        result = export({"migration_run": {"id": str(run.id)}})  # pylint: disable=no-value-for-parameter

    assert result is False
    assert not begun
    run.refresh_from_db()
    assert run.status == status
    assert {"event": "migration_run_not_pending", "status": status} in [
        {key: log.get(key) for key in ("event", "status")} for log in logs
    ]


@pytest.mark.django_db
def test_export_queued_before_migration_runs_takes_the_run_in_progress():
    """A task queued before MigrationRun only names its workspace: it migrates
    the run in progress of that workspace."""
    run = factories.MigrationRunFactory()

    assert _get_run({"workspace": {"id": str(run.workspace_id)}}) == run


def test_export_calls_get_workspace_structure(run):
    """export() calls source_backend.get_workspace_structure() to get the folder tree."""
    source_backend, _, _ = _run_export(run)
    source_backend.get_workspace_structure.assert_called_once_with(run)


def test_export_skips_file_truncation_when_limit_is_zero(run, settings):
    """export() does not touch the folder tree when the limit is 0."""
    settings.MIGRATION_FILE_LIMIT_PER_WORKSPACE = 0
    folder_tree = SourceFolder(name="root", files=[MagicMock()])

    _run_export(run, source_folder=folder_tree)

    assert len(folder_tree.files) == 1


def test_export_truncates_files_when_limit_is_set_and_exceeded(run, settings):
    """export() truncates the folder tree and marks the workspace as is_truncated."""
    settings.MIGRATION_FILE_LIMIT_PER_WORKSPACE = 1
    folder_tree = SourceFolder(name="root", files=[MagicMock(), MagicMock()])

    _run_export(run, source_folder=folder_tree)

    assert run.is_truncated is True
    assert len(folder_tree.files) == 1
    run.save.assert_any_call(update_fields=["is_truncated", "updated_at"])


def test_export_does_not_flag_workspace_when_limit_is_set_but_not_exceeded(
    run, settings
):
    """export() does not mark the workspace as is_truncated when it's under the limit."""
    settings.MIGRATION_FILE_LIMIT_PER_WORKSPACE = 5
    folder_tree = SourceFolder(name="root", files=[MagicMock()])

    _run_export(run, source_folder=folder_tree)

    assert run.is_truncated is False


def test_export_builds_local_folder(workspace, run):
    """export() calls FolderCreator.create_folder() with workspace, folder tree, and source backend."""
    folder_tree = SourceFolder(name="root")
    source_backend, creator, _ = _run_export(run, source_folder=folder_tree)
    creator.create_folder.assert_called_once_with(
        workspace, folder_tree, source_backend, resumed_ids=frozenset()
    )


def test_export_calls_prepare_export(run):
    """export() calls source_backend.prepare_export() with the local folder path."""
    source_backend, _, _ = _run_export(run)
    source_backend.prepare_export.assert_called_once_with(run, "/tmp/ws-1")


def test_export_persists_download_errors_on_the_run(run):
    """export() persists FolderCreator.failed_files onto the run's download_errors."""
    failed_files = [{"name": "broken.docx", "error": "403 Forbidden"}]
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator") as mock_fc,
        patch("core.processing.tasks.DestinationRegistry"),
    ):
        mock_sm.return_value.get_backend.return_value.get_workspace_structure.return_value = SourceFolder(
            name="root"
        )
        mock_fc.return_value.create_folder.return_value = "/tmp/ws-1"
        mock_fc.return_value.failed_files = failed_files

        export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

    assert run.download_errors == failed_files
    run.save.assert_called()


def test_export_keeps_earlier_download_errors_when_the_source_token_expires(run):
    """An expired source token stops the run with that error, so the user is
    asked to log in again, and keeps the files that failed before it."""
    files = [
        SourceFile(id=f"f{i}", name=f"doc{i}", extension=".pdf", download_url="")
        for i in range(3)
    ]
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.IntegrityTracker"),
        patch("core.processing.tasks.DestinationRegistry"),
    ):
        source_backend = mock_sm.return_value.get_backend.return_value
        source_backend.get_workspace_structure.return_value = SourceFolder(
            name="root", files=files
        )
        source_backend.download_file.side_effect = [
            RuntimeError("504 Gateway Timeout"),
            ResanaTokenExpired("Resana offline token is no longer valid."),
        ]

        with pytest.raises(ResanaTokenExpired):
            export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

    assert source_backend.download_file.call_count == 2
    assert [error["name"] for error in run.download_errors] == [
        "doc0.pdf",
        "doc1.pdf",
    ]


def test_export_marks_the_run_processing_before_starting(run):
    """export() sets the run PROCESSING before the source is called."""
    source_backend = MagicMock()

    def check_processing(_run):
        run.mark_processing.assert_called_once_with()
        raise RuntimeError("stop")

    source_backend.begin_export.side_effect = check_processing
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        pytest.raises(RuntimeError, match="stop"),
    ):
        mock_sm.return_value.get_backend.return_value = source_backend
        export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter


def test_export_clears_previous_run_rejected_files_before_starting(
    run, clear_previous_runs
):
    """export() deletes the rejected files zips of a previous run before the source
    is called."""
    source_backend = MagicMock()

    def check_clear(_run):
        clear_previous_runs.assert_called_once_with(run)
        raise RuntimeError("stop")

    source_backend.begin_export.side_effect = check_clear
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        pytest.raises(RuntimeError, match="stop"),
    ):
        mock_sm.return_value.get_backend.return_value = source_backend
        export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter


def test_export_does_not_save_download_errors_when_all_files_succeed(run, settings):
    """export() does not touch/save download_errors when no file failed."""
    settings.MIGRATION_FILE_LIMIT_PER_WORKSPACE = 0
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator") as mock_fc,
        patch("core.processing.tasks.DestinationRegistry"),
    ):
        mock_sm.return_value.get_backend.return_value.get_workspace_structure.return_value = SourceFolder(
            name="root"
        )
        mock_fc.return_value.create_folder.return_value = "/tmp/ws-1"
        mock_fc.return_value.failed_files = []
        mock_fc.return_value.files_count = 1
        mock_fc.return_value.files_success = 1

        export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

    run.save.assert_not_called()


def test_export_saves_download_errors_with_update_fields(run, settings):
    """export() saves download_errors with update_fields=["download_errors"] only."""
    settings.MIGRATION_FILE_LIMIT_PER_WORKSPACE = 0
    failed_files = [{"name": "broken.docx", "error": "403 Forbidden"}]
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator") as mock_fc,
        patch("core.processing.tasks.DestinationRegistry"),
    ):
        mock_sm.return_value.get_backend.return_value.get_workspace_structure.return_value = SourceFolder(
            name="root"
        )
        mock_fc.return_value.create_folder.return_value = "/tmp/ws-1"
        mock_fc.return_value.failed_files = failed_files
        mock_fc.return_value.files_count = 2
        mock_fc.return_value.files_success = 1

        export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

    run.save.assert_called_once_with(update_fields=["download_errors", "updated_at"])


def test_export_fails_when_all_downloads_fail(run):
    """export() raises instead of returning True when every download failed,
    and no destination export runs."""
    failed_files = [
        {"name": "a.docx", "error": "boom"},
        {"name": "b.docx", "error": "boom"},
    ]
    dest_backend = MagicMock()
    dest_backend.name = "archive"

    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator") as mock_fc,
        patch("core.processing.tasks.DestinationRegistry") as mock_dr,
    ):
        mock_sm.return_value.get_backend.return_value.get_workspace_structure.return_value = SourceFolder(
            name="root"
        )
        mock_fc.return_value.create_folder.return_value = "/tmp/ws-1"
        mock_fc.return_value.failed_files = failed_files
        mock_fc.return_value.files_count = 2
        mock_fc.return_value.files_success = 0
        mock_dr.get.return_value = dest_backend

        with pytest.raises(RuntimeError):
            export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

    dest_backend.export.assert_not_called()


def test_export_calls_the_destination_of_the_run(run):
    """export() exports to the destination of the run only."""
    dest_drive = MagicMock()
    dest_drive.name = "drive"

    _, _, mock_dest_registry = _run_export(run, dest_backend=dest_drive)

    mock_dest_registry.get.assert_called_once_with("drive")
    dest_drive.export.assert_called_once_with(run, "/tmp/ws-1", source_ids={})


# ---------------------------------------------------------------------------
# Integrity tracking
# ---------------------------------------------------------------------------


@pytest.fixture()
def mock_tracker_cls():
    with patch("core.processing.tasks.IntegrityTracker") as tracker_cls:
        yield tracker_cls


def _run_export_with_tracker(run, dest_backend, setup_creator=None):
    """Run export() with standard mocks; return (creator, source folder)."""
    folder = SourceFolder(name="root")
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator") as mock_fc,
        patch("core.processing.tasks.DestinationRegistry") as mock_dr,
    ):
        mock_sm.return_value.get_backend.return_value.get_workspace_structure.return_value = folder
        creator = mock_fc.return_value
        creator.create_folder.return_value = "/tmp/ws-1"
        creator.failed_files = []
        if setup_creator:
            setup_creator(creator)
        mock_dr.get.return_value = dest_backend

        export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter
    return creator, folder


def _destination(name):
    destination = MagicMock()
    destination.name = name
    return destination


def test_export_feeds_integrity_tracker_and_saves_it(workspace, run, mock_tracker_cls):
    """export() gives the tracker the kept files, the retrieval and the
    destination, then saves the report of a successful run."""
    dest_drive = _destination("drive")

    creator, folder = _run_export_with_tracker(run, dest_drive)

    mock_tracker_cls.assert_called_once_with(workspace, folder)
    tracker = mock_tracker_cls.return_value
    tracker.set_kept_files.assert_called_once_with(folder)
    tracker.set_retrieval.assert_called_once_with(
        creator, creator.get_workspace_path.return_value
    )
    tracker.add_exported_destination.assert_called_once_with(dest_drive)
    tracker.save.assert_called_once_with(ANY, run_failed=False)


def test_export_saves_integrity_report_when_a_destination_fails(run, mock_tracker_cls):
    """A failing destination is still checked and the original error propagates."""
    dest_drive = _destination("drive")
    dest_drive.export.side_effect = RuntimeError("Drive down")

    with pytest.raises(RuntimeError, match="Drive down"):
        _run_export_with_tracker(run, dest_drive)

    tracker = mock_tracker_cls.return_value
    tracker.add_exported_destination.assert_called_once_with(dest_drive)
    tracker.save.assert_called_once_with(ANY, run_failed=True)


def test_export_saves_integrity_report_when_all_downloads_fail(run, mock_tracker_cls):
    """The report is also saved when the run stops during retrieval."""

    def all_downloads_failed(creator):
        creator.failed_files = [{"id": "f1", "name": "a", "path": "a", "error": "x"}]
        creator.files_count = 1
        creator.files_success = 0

    with pytest.raises(RuntimeError, match="failed to download"):
        _run_export_with_tracker(run, _destination("drive"), all_downloads_failed)

    mock_tracker_cls.return_value.save.assert_called_once_with(ANY, run_failed=True)


# ---------------------------------------------------------------------------
# begin_export() / finalize_export() hooks (#215)
# ---------------------------------------------------------------------------


def test_export_calls_begin_export_before_get_workspace_structure(run):
    """begin_export() must run before any file is read from the source."""
    calls = []
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator") as mock_fc,
        patch("core.processing.tasks.DestinationRegistry"),
    ):

        def get_workspace_structure(_ws):
            calls.append("structure")
            return SourceFolder(name="root")

        source_backend = mock_sm.return_value.get_backend.return_value
        source_backend.begin_export.side_effect = lambda ws: calls.append("begin")
        source_backend.get_workspace_structure.side_effect = get_workspace_structure
        mock_fc.return_value.create_folder.return_value = "/tmp/ws-1"

        export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

    assert calls == ["begin", "structure"]


def test_export_calls_finalize_export_after_destinations(run):
    """finalize_export() must run after every destination has been processed."""
    source_backend, _, _ = _run_export(run)
    source_backend.finalize_export.assert_called_once_with(run)


def test_export_calls_finalize_export_even_when_get_workspace_structure_raises(run):
    """finalize_export() must still run if the migration body raises partway through."""
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator"),
        patch("core.processing.tasks.DestinationRegistry"),
    ):
        source_backend = mock_sm.return_value.get_backend.return_value
        source_backend.get_workspace_structure.side_effect = RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

    source_backend.finalize_export.assert_called_once_with(run)


def test_export_calls_finalize_export_even_when_begin_export_raises(run):
    """A partial begin_export() (e.g. locked, then a grant fails) must still be reversed."""
    with (
        patch("core.processing.tasks._get_run", return_value=run),
        patch("core.processing.tasks.SourceManager") as mock_sm,
        patch("core.processing.tasks.FolderCreator"),
        patch("core.processing.tasks.DestinationRegistry"),
    ):
        source_backend = mock_sm.return_value.get_backend.return_value
        source_backend.begin_export.side_effect = RuntimeError("grant failed")

        with pytest.raises(RuntimeError, match="grant failed"):
            export(EXPORT_DATA)  # pylint: disable=no-value-for-parameter

    source_backend.get_workspace_structure.assert_not_called()
    source_backend.finalize_export.assert_called_once_with(run)


def test_export_calls_begin_export_with_the_run(run):
    """begin_export() receives the run being migrated."""
    source_backend, _, _ = _run_export(run)
    source_backend.begin_export.assert_called_once_with(run)


# ---------------------------------------------------------------------------
# list_work_dir
# ---------------------------------------------------------------------------


def test_list_work_dir_logs_files(tmp_path, settings):
    """list_work_dir() iterates over files and directories in APP_WORK_DIR."""
    settings.APP_WORK_DIR = str(tmp_path)
    (tmp_path / "file.txt").write_text("content")
    (tmp_path / "subdir").mkdir()

    list_work_dir()  # must not raise — logging is the side effect


# ---------------------------------------------------------------------------
# list_workspace_dir
# ---------------------------------------------------------------------------


def test_list_workspace_dir_logs_files(tmp_path, settings):
    """list_workspace_dir() walks the workspace directory and logs each file."""
    settings.APP_WORK_DIR = str(tmp_path)
    ws = MagicMock(spec=Workspace)
    ws.id = "ws-log"
    workspace_dir = tmp_path / "workspace_ws-log"
    workspace_dir.mkdir()
    (workspace_dir / "doc.pdf").write_text("data")

    list_workspace_dir(ws)  # must not raise


# ---------------------------------------------------------------------------
# cleanup_workspace_dir
# ---------------------------------------------------------------------------


def test_cleanup_workspace_dir_deletes_folder_and_archive(tmp_path, settings):
    """cleanup_workspace_dir() deletes the local folder and the S3 archive."""
    settings.APP_WORK_DIR = str(tmp_path)
    ws = MagicMock(spec=Workspace)
    ws.id = "ws-clean"
    workspace_dir = tmp_path / "workspace_ws-clean"
    workspace_dir.mkdir()

    with patch("core.processing.tasks.ArchiveManager") as mock_archive_cls:
        cleanup_workspace_dir(ws)

    assert not workspace_dir.exists()
    mock_archive_cls.return_value.delete_archive.assert_called_once_with(ws)


# ---------------------------------------------------------------------------
# debug_folder
# ---------------------------------------------------------------------------


def test_debug_folder_recurses_into_children():
    """debug_folder() recurses into nested SourceFolders without error."""
    folder = SourceFolder(
        name="root",
        children=[
            SourceFolder(name="child", children=[SourceFolder(name="grandchild")])
        ],
    )

    debug_folder(folder)  # must not raise


# ---------------------------------------------------------------------------
# create_task_result_on_publish
# ---------------------------------------------------------------------------


def test_create_task_result_on_publish_stores_result():
    """create_task_result_on_publish() calls TaskResult.store_result when 'task' is in headers."""
    headers = {
        "task": "core.processing.tasks.export",
        "id": "task-uuid-123",
        "argsrepr": "[]",
        "kwargsrepr": "{}",
    }

    with patch("core.processing.tasks.TaskResult") as mock_task_result_cls:
        create_task_result_on_publish(headers=headers)

    mock_task_result_cls.objects.store_result.assert_called_once()


def test_create_task_result_on_publish_skips_when_no_task_key():
    """create_task_result_on_publish() returns early when 'task' is not in headers."""
    with patch("core.processing.tasks.TaskResult") as mock_task_result_cls:
        create_task_result_on_publish(headers={"id": "some-id"})

    mock_task_result_cls.objects.store_result.assert_not_called()


# ---------------------------------------------------------------------------
# task_success / task_failure signal handlers
# ---------------------------------------------------------------------------


def _finished_task(run, task_id="task-id-1"):
    """Sender and ExtraTaskInfo of the finished export task of run."""
    sender = MagicMock()
    sender.request.id = task_id
    task_result = MagicMock(spec=TaskResult)
    task_result.date_created = timezone.now()
    extra_task = MagicMock(spec=ExtraTaskInfo)
    extra_task.task_result = task_result
    extra_task.workspace = run.workspace
    extra_task.migration_run = run
    extra_task.integrity_report = {}
    return sender, extra_task


def _patch_lookups(extra_task):
    """Make the handlers find extra_task, without the database."""
    task_result_patch = patch("core.processing.tasks.TaskResult")
    extra_task_patch = patch("core.processing.tasks.ExtraTaskInfo")

    class _Lookups:
        def __enter__(self):
            mock_tr_cls = task_result_patch.__enter__()
            mock_et_cls = extra_task_patch.__enter__()
            mock_tr_cls.objects.filter.return_value.first.return_value = (
                extra_task.task_result
            )
            mock_et_cls.objects.select_related.return_value.filter.return_value.first.return_value = extra_task
            return self

        def __exit__(self, *exc_info):
            extra_task_patch.__exit__(*exc_info)
            task_result_patch.__exit__(*exc_info)

    return _Lookups()


def test_task_success_handler_cleans_up(run):
    """task_success() deletes the local folder; the destination set the status."""
    sender, extra_task = _finished_task(run)

    with (
        _patch_lookups(extra_task),
        patch("core.processing.tasks.cleanup_workspace_dir") as mock_cleanup,
        patch("core.processing.tasks.posthog_capture"),
        patch("core.processing.tasks.workspaces_counts", return_value={}),
    ):
        task_success_handler(sender=sender)

    mock_cleanup.assert_called_once_with(run.workspace)
    run.set_status.assert_not_called()


def test_task_success_handler_skips_an_export_that_did_not_start(run, monkeypatch):
    """An export that left its run alone has nothing to report or clean."""
    sender, _extra_task = _finished_task(run)
    handled = []
    monkeypatch.setattr("core.processing.tasks.cleanup_workspace_dir", handled.append)
    monkeypatch.setattr(
        "core.processing.tasks.capture_migration_finished",
        lambda *args: handled.append(args),
    )

    task_success_handler(sender=sender, result=False)

    assert not handled


def test_task_success_handler_skips_tasks_without_run(run):
    """A task with no run, e.g. not an export, is left alone."""
    sender, extra_task = _finished_task(run)
    extra_task.migration_run = None

    with (
        _patch_lookups(extra_task),
        patch("core.processing.tasks.cleanup_workspace_dir") as mock_cleanup,
    ):
        task_success_handler(sender=sender)

    mock_cleanup.assert_not_called()


def test_task_failure_handler_finishes_the_run_as_failure(run):
    """task_failure() finishes the run as FAILURE: a run already finished or
    cleared keeps its status (see MigrationRun.finish)."""
    sender, extra_task = _finished_task(run)

    with (
        _patch_lookups(extra_task),
        patch("core.processing.tasks.cleanup_workspace_dir"),
        patch("core.processing.tasks.MailsManager"),
        patch("core.processing.tasks.posthog_capture"),
        patch("core.processing.tasks.workspaces_counts", return_value={}),
    ):
        task_failure_handler(sender=sender)

    run.refresh_from_db.assert_called_once_with()
    run.finish.assert_called_once_with(MigrationRun.Status.FAILURE)


@pytest.mark.parametrize(
    "flag_on, resumable_run, resumable",
    [(True, "run", True), (False, "run", False), (True, None, False)],
)
def test_task_failure_handler_sends_fail_mail(
    run, monkeypatch, flag_on, resumable_run, resumable
):
    """Once its Drive folder was created, a failed run sends the fail mail,
    telling it can be resumed when the flag is on and the run resumable."""
    run.status = MigrationRun.Status.PROCESSING
    run.destination_metadata = {"workspace_id": "root"}
    run.workspace.resumable_run.return_value = run if resumable_run else None
    sender, extra_task = _finished_task(run)
    monkeypatch.setattr("core.processing.tasks.is_feature", lambda name, user: flag_on)

    with (
        _patch_lookups(extra_task),
        patch("core.processing.tasks.cleanup_workspace_dir"),
        patch("core.processing.tasks.MailsManager") as mock_mails_cls,
        patch("core.processing.tasks.posthog_capture"),
        patch("core.processing.tasks.workspaces_counts", return_value={}),
    ):
        task_failure_handler(sender=sender, exception=RuntimeError("boom"))

    mock_mails_cls.return_value.send_fail_mail.assert_called_once_with(
        extra_task.user, run, resumable=resumable
    )


# ---------------------------------------------------------------------------
# migration_finished analytics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handler,status",
    [(task_success_handler, "success"), (task_failure_handler, "failure")],
)
def test_task_handlers_capture_migration_finished(run, handler, status):
    """Both end-of-task handlers emit migration_finished with the final status."""
    run.status = MigrationRun.Status.PROCESSING
    run.is_truncated = True
    run.download_errors = [{"name": "a"}, {"name": "b"}]
    run.upload_errors = [{"path": "c"}]
    sender, extra_task = _finished_task(run, "task-id-4")
    extra_task.task_result.date_created = timezone.now() - timedelta(seconds=42)
    extra_task.has_integrity_check_passed = False
    extra_task.integrity_report = {
        "summary": {
            "source_files_count": 7,
            "migrated_files_count": 5,
            "stages": {"ok": 5, "analysis_unfinished": 2},
        }
    }

    with (
        _patch_lookups(extra_task),
        patch("core.processing.tasks.cleanup_workspace_dir"),
        patch("core.processing.tasks.MailsManager"),
        patch("core.processing.tasks.workspaces_counts", return_value={"c": 1}),
        patch(
            "core.processing.tasks.local_files_stats",
            return_value={"workspace_size_bytes": 3},
        ),
        patch("core.processing.tasks.posthog_capture") as capture,
    ):
        handler(sender=sender)

    capture.assert_called_once()
    event, user, properties = capture.call_args.args
    assert event == "migration_finished"
    assert user is extra_task.user
    assert capture.call_args.kwargs == {"run": run}
    assert properties["status"] == status
    assert properties["is_truncated"] is True
    assert properties["download_errors_count"] == 2
    assert properties["upload_errors_count"] == 1
    assert properties["integrity_check_passed"] is False
    assert properties["has_integrity_check_passed"] is False
    assert properties["migrated_files_count"] == 5
    assert properties["source_files_count"] == 7
    assert properties["analysis_unfinished_count"] == 2
    assert 42 <= properties["duration_seconds"] < 60
    assert properties["$set"] == {"c": 1}
    assert properties["workspace_size_bytes"] == 3


def test_migration_finished_file_counts_are_none_without_integrity_report(run):
    """Without integrity check, the file counts are sent as None."""
    sender, extra_task = _finished_task(run, "task-id-5")

    with (
        _patch_lookups(extra_task),
        patch("core.processing.tasks.cleanup_workspace_dir"),
        patch("core.processing.tasks.workspaces_counts", return_value={}),
        patch("core.processing.tasks.posthog_capture") as capture,
    ):
        task_success_handler(sender=sender)

    properties = capture.call_args.args[2]
    assert properties["migrated_files_count"] is None
    assert properties["source_files_count"] is None
    assert properties["analysis_unfinished_count"] is None


def test_migration_finished_counts_zero_unfinished_analyses_in_a_report(run):
    """A report without file under analysis sends 0, not None."""
    sender, extra_task = _finished_task(run, "task-id-6")
    extra_task.integrity_report = {
        "summary": {
            "source_files_count": 1,
            "migrated_files_count": 1,
            "stages": {"ok": 1},
        }
    }

    with (
        _patch_lookups(extra_task),
        patch("core.processing.tasks.cleanup_workspace_dir"),
        patch("core.processing.tasks.workspaces_counts", return_value={}),
        patch("core.processing.tasks.posthog_capture") as capture,
    ):
        task_success_handler(sender=sender)

    assert capture.call_args.args[2]["analysis_unfinished_count"] == 0


def test_export_logs_with_the_workspace(run, console_logs):
    """The logs of a migration should tell its workspace."""
    with patch("core.processing.tasks.log_token_status"):
        _run_export(run)

    task_logs = [
        log for log in console_logs if log["logger"] == "core.processing.tasks"
    ]
    assert task_logs[0] == {
        "event": "Starting workspace ws-1 ...",
        "level": "info",
        "logger": "core.processing.tasks",
        "workspace_id": "ws-1",
        "migration_run_id": "run-1",
    }
    assert task_logs[-1] == {
        "event": "Task done",
        "level": "info",
        "logger": "core.processing.tasks",
        "workspace_id": "ws-1",
        "migration_run_id": "run-1",
    }


def test_export_logs_token_status_before_migrating(workspace, user, run):
    """The tokens of the services the workspace relies on are logged at task start."""
    workspace.source_type = "resana"

    with patch("core.processing.tasks.log_token_status") as mock_log:
        _run_export(run)

    mock_log.assert_called_once_with(
        ANY,
        "Before migrating workspace ws-1",
        user,
        resana=True,
        drive=True,
        run=run,
    )


def test_export_logs_token_status_only_for_used_services(workspace, user, run):
    """No token is flagged for a source or destination the workspace doesn't use."""
    workspace.source_type = "osmose"
    run.destination = "archive"

    with patch("core.processing.tasks.log_token_status") as mock_log:
        _run_export(run)

    mock_log.assert_called_once_with(
        ANY,
        "Before migrating workspace ws-1",
        user,
        resana=False,
        drive=False,
        run=run,
    )


def test_export_goes_on_when_every_file_was_migrated_by_a_resumed_run(
    run, mock_tracker_cls
):
    """A resumption with nothing left to download still exports."""
    dest_drive = _destination("drive")

    def all_files_migrated(creator):
        creator.files_count = 2
        creator.files_success = 0
        creator.migrated_ids = {"f1", "f2"}

    _run_export_with_tracker(run, dest_drive, all_files_migrated)

    dest_drive.export.assert_called_once()
    mock_tracker_cls.return_value.save.assert_called_once_with(ANY, run_failed=False)


def test_export_passes_the_source_id_of_each_downloaded_item(run, mock_tracker_cls):  # pylint: disable=unused-argument
    """The destination tracks each file and folder by its source id."""
    dest_drive = _destination("drive")

    def one_file_written(creator):
        creator.written_files = {"f1": "docs/a.txt"}
        creator.written_folders = {"d1": "docs"}

    _run_export_with_tracker(run, dest_drive, one_file_written)

    dest_drive.export.assert_called_once_with(
        run, "/tmp/ws-1", source_ids={"docs/a.txt": "f1", "docs": "d1"}
    )
