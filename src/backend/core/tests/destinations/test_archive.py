"""Tests for ArchiveDestinationBackend."""

from unittest.mock import MagicMock, patch

import pytest

from core.backends.destination import AbstractDestinationBackend
from core.destinations.archive.backend import ArchiveDestinationBackend
from core.models import MigrationRun, Workspace


@pytest.fixture(autouse=True)
def _patch_mails_manager():
    """Prevent real MailsManager calls (DB access) across all tests in this module."""
    with patch("core.destinations.archive.backend.MailsManager") as mock_cls:
        mock_cls.return_value.send_migration_mail = MagicMock()
        yield mock_cls


def _make_run(members=None):
    """An archive run of workspace ws-1."""
    run = MagicMock(spec=MigrationRun)
    run.workspace = MagicMock(spec=Workspace)
    run.workspace.id = "ws-1"
    run.workspace.members = members or []
    run.user = MagicMock()
    run.destination_metadata = {}
    return run


def test_export_sends_download_mail(_patch_mails_manager, settings):
    """export() sends the archive download email to the user after uploading,
    via the generic MailsManager.send_migration_mail()."""
    settings.LOGIN_REDIRECT_URL = "http://localhost:3010"
    run = _make_run()
    user = run.user

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.upload_archive.return_value = "http://s3.example.com/ws.zip"

        backend = ArchiveDestinationBackend()
        backend.export(run, "/tmp/workspace")

    mock_send = _patch_mails_manager.return_value.send_migration_mail
    mock_send.assert_called_once()
    args, kwargs = mock_send.call_args
    assert args[:3] == (user, run, "archive_download")
    assert str(args[3]["title"])
    assert kwargs == {}


def test_export_mail_links_to_frontend_not_raw_s3_url(_patch_mails_manager, settings):
    """The mail must never carry the raw S3 presigned URL: it must link to the
    frontend download page, which will fetch a short-lived URL once authenticated."""
    settings.LOGIN_REDIRECT_URL = "http://localhost:3010"
    run = _make_run()

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.upload_archive.return_value = (
            "http://s3.example.com/ws.zip?sig=secret"
        )

        backend = ArchiveDestinationBackend()
        backend.export(run, "/tmp/workspace")

    mock_send = _patch_mails_manager.return_value.send_migration_mail
    args, _kwargs = mock_send.call_args
    download_url = args[3]["download_url"]
    assert download_url == "http://localhost:3010/download-archive/?workspaceId=ws-1"


def test_implements_abstract_destination():
    """ArchiveDestinationBackend must be a concrete implementation of AbstractDestinationBackend."""
    assert issubclass(ArchiveDestinationBackend, AbstractDestinationBackend)


def test_name_is_archive():
    """name must be 'archive'."""
    assert ArchiveDestinationBackend.name == "archive"


def test_label_is_set():
    """label must be a non-empty string."""
    assert isinstance(ArchiveDestinationBackend.label, str)
    assert ArchiveDestinationBackend.label != ""


def test_export_creates_zip():
    """export() zips the local folder."""
    run = _make_run()
    workspace = run.workspace

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.upload_archive.return_value = "http://s3.example.com/ws.zip"

        backend = ArchiveDestinationBackend()
        backend.export(run, "/tmp/workspace")

    mock_manager.zip_workspace_folder.assert_called_once_with(workspace)


def test_export_uploads_to_s3():
    """export() uploads the archive to S3."""
    run = _make_run()
    workspace = run.workspace

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.upload_archive.return_value = "http://s3.example.com/ws.zip"

        backend = ArchiveDestinationBackend()
        backend.export(run, "/tmp/workspace")

    mock_manager.upload_archive.assert_called_once_with(workspace)


def test_export_sets_status_success():
    """export() sets destination status to SUCCESS on success."""
    run = _make_run()

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.upload_archive.return_value = "http://s3.example.com/ws.zip"

        backend = ArchiveDestinationBackend()
        backend.export(run, "/tmp/workspace")

    run.set_status.assert_called_once_with(MigrationRun.Status.SUCCESS)
    assert run.destination_metadata == {"s3_key": "http://s3.example.com/ws.zip"}


def test_export_includes_any_extra_files_in_local_folder():
    """export() zips the entire local folder, including any extra files (e.g. members CSV)."""
    run = _make_run()
    workspace = run.workspace

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.upload_archive.return_value = "http://s3.example.com/ws.zip"

        backend = ArchiveDestinationBackend()
        backend.export(run, "/tmp/workspace")

    # zip_workspace_folder is called with the workspace (folder path is derived internally)
    # — the entire folder is zipped, whatever it contains.
    mock_manager.zip_workspace_folder.assert_called_once_with(workspace)


def test_export_writes_users_csv_then_removes_it(tmp_path):
    """export() writes users_list_by_migrator.csv before zipping then removes it so Drive won't upload it."""
    run = _make_run(
        members=[{"name": "Dupont", "firstName": "Jean", "email": "jean@example.com"}]
    )
    csv_path = tmp_path / "users_list_by_migrator.csv"

    def assert_csv_exists_during_zip(_ws):
        assert csv_path.exists()
        assert csv_path.read_text().strip() == "Dupont,Jean,jean@example.com"

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.zip_workspace_folder.side_effect = assert_csv_exists_during_zip
        mock_manager.upload_archive.return_value = "http://s3.example.com/ws.zip"

        ArchiveDestinationBackend().export(run, str(tmp_path))

    assert not csv_path.exists()


def test_export_skips_users_csv_when_no_members(tmp_path):
    """export() does not write users_list_by_migrator.csv when workspace.members is empty."""
    run = _make_run()

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.upload_archive.return_value = "http://s3.example.com/ws.zip"

        backend = ArchiveDestinationBackend()
        backend.export(run, str(tmp_path))

    assert not (tmp_path / "users_list_by_migrator.csv").exists()


def test_get_download_url_returns_presigned_url():
    """get_download_url() delegates to ArchiveManager.get_download_url()."""
    run = _make_run()

    with patch("core.destinations.archive.backend.ArchiveManager") as mock_manager_cls:
        mock_manager = mock_manager_cls.return_value
        mock_manager.get_download_url.return_value = (
            "http://s3.example.com/ws.zip?token=abc"
        )

        backend = ArchiveDestinationBackend()
        url = backend.get_download_url(run)

    mock_manager.get_download_url.assert_called_once_with(run)
    assert url == "http://s3.example.com/ws.zip?token=abc"
