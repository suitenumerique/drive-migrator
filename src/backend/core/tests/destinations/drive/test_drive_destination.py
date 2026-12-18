"""Tests for DriveDestinationBackend."""

from datetime import timedelta
from unittest.mock import ANY, MagicMock, call, patch

from django.utils import timezone

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, Timeout
from structlog.testing import capture_logs

from core import factories
from core.backends.destination import (
    AbstractDestinationBackend,
    AccountPolicy,
    RejectedFile,
)
from core.destinations.drive.backend import DriveDestinationBackend
from core.destinations.drive.drive_backend import DriveTokenExpired, FileRejection
from core.encryption import encrypt_token
from core.models import MigrationRun, Workspace


@pytest.fixture(autouse=True)
def _no_migrated_items(monkeypatch):
    """The runs here are mocks: test_drive_migrated_items tests the tracking."""
    monkeypatch.setattr(DriveDestinationBackend, "_track", lambda *a, **kw: None)


@pytest.fixture(autouse=True)
def _patch_mails_manager():
    """Prevent real MailsManager calls (DB access) across all tests in this module."""
    with patch("core.destinations.drive.backend.MailsManager") as mock_cls:
        mock_cls.return_value.send_migration_mail = MagicMock()
        yield mock_cls


@pytest.fixture(autouse=True, name="rejected_files_archive")
def fixture_rejected_files_archive():
    """Capture what export() hands to the rejected files archive."""
    with patch("core.destinations.drive.backend.RejectedFilesArchive") as mock_cls:
        yield mock_cls


def _recorded(rejected_files_archive):
    """Files the last export() reported as refused."""
    _, rejected = rejected_files_archive.return_value.build.call_args.args
    return rejected


def test_implements_abstract_destination():
    assert issubclass(DriveDestinationBackend, AbstractDestinationBackend)


def test_name_is_drive():
    assert DriveDestinationBackend.name == "drive"


def test_label_is_set():
    assert isinstance(DriveDestinationBackend.label, str)
    assert DriveDestinationBackend.label != ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_run(user=None, members=None):
    """A Drive run of a workspace, started by user."""
    run = MagicMock(spec=MigrationRun)
    run.workspace = MagicMock(spec=Workspace)
    run.workspace.title = "My Workspace"
    run.workspace.members = members or []
    run.user = user
    run.destination_metadata = {}
    return run


def _make_user(email="alice@example.com"):
    member = MagicMock()
    member.email = email
    return member


# ---------------------------------------------------------------------------
# service_account mode (DRIVE_AUTH_MODE = "service_account")
# ---------------------------------------------------------------------------


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_uses_service_account_backend(
    mock_cls, tmp_path, settings
):
    """In service_account mode, export() instantiates DriveServiceAccountBackend."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}

    DriveDestinationBackend().export(_make_run(), str(tmp_path))

    mock_cls.assert_called_once_with()


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_creates_root_folder(mock_cls, tmp_path, settings):
    """export() creates a root Drive folder named after the workspace title."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()

    DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.create_folder.assert_called_once_with("My Workspace")


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_stores_root_id_in_metadata(mock_cls, tmp_path, settings):
    """export() stores the root folder ID in destination_metadata."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()

    DriveDestinationBackend().export(workspace, str(tmp_path))

    assert workspace.destination_metadata == {"workspace_id": "root-uuid"}


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_creates_subfolders(mock_cls, tmp_path, settings):
    """export() mirrors the local folder tree as Drive subfolders."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.create_subfolder.return_value = {"id": "sub-uuid"}
    (tmp_path / "docs").mkdir()

    DriveDestinationBackend().export(_make_run(), str(tmp_path))

    mock_backend.create_subfolder.assert_called_once_with("docs", parent_id="root-uuid")


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_uploads_files(mock_cls, tmp_path, settings):
    """export() uploads each file via the 3-step Drive upload process."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.create_file_item.return_value = {
        "id": "file-uuid",
        "policy": "https://s3.example.com/file.pdf?sig=x",
    }
    (tmp_path / "report.pdf").write_bytes(b"content")

    DriveDestinationBackend().export(_make_run(), str(tmp_path))

    mock_backend.create_file_item.assert_called_once_with(
        "report.pdf", parent_id="root-uuid", size=7, item_id=ANY
    )
    mock_backend.upload_to_s3.assert_called_once_with(
        "https://s3.example.com/file.pdf?sig=x", str(tmp_path / "report.pdf")
    )
    mock_backend.notify_upload_ended.assert_called_once_with("file-uuid")


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_shares_with_migration_user_in_drive(
    mock_cls, tmp_path, settings
):
    """In service_account mode, migration_user is shared when they exist in Drive."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.find_user_by_email.return_value = {"id": "user-uuid"}
    workspace = _make_run(user=_make_user("alice@example.com"))

    DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.find_user_by_email.assert_any_call("alice@example.com")
    mock_backend.share_with_user.assert_any_call("root-uuid", "user-uuid")


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_invites_migration_user_not_in_drive(
    mock_cls, tmp_path, settings
):
    """In service_account mode, migration_user is invited when not registered in Drive."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.find_user_by_email.return_value = None
    workspace = _make_run(user=_make_user("new@example.com"))

    DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.invite_by_email.assert_any_call("root-uuid", "new@example.com")


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_skips_sharing_when_no_migration_user(
    mock_cls, tmp_path, settings
):
    """In service_account mode, sharing is skipped when migration_user is None."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}

    DriveDestinationBackend().export(_make_run(user=None), str(tmp_path))

    mock_backend.find_user_by_email.assert_not_called()
    mock_backend.share_with_user.assert_not_called()
    mock_backend.invite_by_email.assert_not_called()


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_shares_with_workspace_members_in_drive(
    mock_cls, tmp_path, settings
):
    """In service_account mode, workspace members who exist in Drive are shared."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.find_user_by_email.return_value = {"id": "user-uuid"}
    workspace = _make_run(
        members=[
            {"email": "jean@example.com"},
            {"email": "alice@example.com"},
        ]
    )

    DriveDestinationBackend().export(workspace, str(tmp_path))

    emails_queried = [c.args[0] for c in mock_backend.find_user_by_email.call_args_list]
    assert "jean@example.com" in emails_queried
    assert "alice@example.com" in emails_queried
    assert mock_backend.share_with_user.call_count == 2


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_invites_unknown_workspace_members(
    mock_cls, tmp_path, settings
):
    """In service_account mode, members not in Drive are invited by email."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.find_user_by_email.return_value = None
    workspace = _make_run(members=[{"email": "jean@example.com"}])

    DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.invite_by_email.assert_called_with("root-uuid", "jean@example.com")


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_members_already_shared_with_are_skipped(mock_cls, tmp_path, settings):
    """A resumed run shares again what its failed run already shared: Drive
    refuses it, and the export goes on to the next member and to the end."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.find_user_by_email.return_value = None
    mock_backend.invite_by_email.return_value = False
    workspace = _make_run(
        members=[{"email": "jean@example.com"}, {"email": "anne@example.com"}]
    )

    with capture_logs() as logs:
        DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.invite_by_email.assert_any_call("root-uuid", "jean@example.com")
    mock_backend.invite_by_email.assert_any_call("root-uuid", "anne@example.com")
    assert [log["event"] for log in logs].count("drive_already_shared") == 2
    workspace.finish.assert_called_once_with(MigrationRun.Status.SUCCESS)


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_sets_status_success(mock_cls, tmp_path, settings):
    """export() finishes the run as SUCCESS after successful upload."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()

    DriveDestinationBackend().export(workspace, str(tmp_path))

    workspace.finish.assert_called_once_with(MigrationRun.Status.SUCCESS)
    workspace.save.assert_called()


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_service_account_mode_does_not_double_share_migration_user_who_is_also_member(
    mock_cls, tmp_path, settings
):
    """Migration user who is also a workspace member is shared only once."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.find_user_by_email.return_value = {"id": "user-uuid"}
    workspace = _make_run(
        user=_make_user("alice@example.com"),
        members=[{"email": "alice@example.com"}],
    )

    DriveDestinationBackend().export(workspace, str(tmp_path))

    emails_queried = [c.args[0] for c in mock_backend.find_user_by_email.call_args_list]
    assert emails_queried.count("alice@example.com") == 1


# ---------------------------------------------------------------------------
# user token modes (DRIVE_AUTH_MODE = "user_token" or "user_exchanged_token")
# ---------------------------------------------------------------------------


@pytest.fixture(name="user_auth_mode", params=["user_token", "user_exchanged_token"])
def fixture_user_auth_mode(request, settings):
    """Run the test in each mode acting as the migration user."""
    settings.DRIVE_AUTH_MODE = request.param


@pytest.mark.usefixtures("user_auth_mode")
@patch("core.destinations.drive.backend.make_user_drive_backend")
def test_user_token_mode_uses_user_token_backend(mock_cls, tmp_path):
    """In user token modes, export() builds the user backend with the user and
    the credential of the run."""
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    user = MagicMock()
    run = _make_run(user=user)

    DriveDestinationBackend().export(run, str(tmp_path))

    mock_cls.assert_called_once_with(user, run.drive_credential.return_value)


@pytest.mark.usefixtures("user_auth_mode")
@patch("core.destinations.drive.backend.make_user_drive_backend")
def test_user_token_mode_does_not_share_with_migration_user(mock_cls, tmp_path):
    """In user token modes, migration_user is already owner — sharing is skipped."""
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run(user=_make_user("alice@example.com"))

    DriveDestinationBackend().export(workspace, str(tmp_path))

    emails_queried = [c.args[0] for c in mock_backend.find_user_by_email.call_args_list]
    assert "alice@example.com" not in emails_queried


@pytest.mark.usefixtures("user_auth_mode")
@patch("core.destinations.drive.backend.make_user_drive_backend")
def test_user_token_mode_still_shares_with_other_members(mock_cls, tmp_path):
    """In user token modes, other workspace members (not the migration user) are still shared."""
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.find_user_by_email.return_value = {"id": "other-user-uuid"}
    workspace = _make_run(
        user=_make_user("alice@example.com"),
        members=[
            {"email": "alice@example.com"},  # should be skipped
            {"email": "bob@example.com"},  # should be shared
        ],
    )

    DriveDestinationBackend().export(workspace, str(tmp_path))

    emails_queried = [c.args[0] for c in mock_backend.find_user_by_email.call_args_list]
    assert "alice@example.com" not in emails_queried
    assert "bob@example.com" in emails_queried


@pytest.mark.usefixtures("user_auth_mode")
@patch("core.destinations.drive.backend.make_user_drive_backend")
def test_user_token_mode_shares_with_members_even_without_migration_user(
    mock_cls, tmp_path
):
    """In user token modes with no migration_user, members are still shared normally."""
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.find_user_by_email.return_value = {"id": "user-uuid"}
    workspace = _make_run(
        user=None,
        members=[{"email": "bob@example.com"}],
    )

    DriveDestinationBackend().export(workspace, str(tmp_path))

    emails_queried = [c.args[0] for c in mock_backend.find_user_by_email.call_args_list]
    assert "bob@example.com" in emails_queried


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_sharing_disabled_skips_share_members(mock_cls, tmp_path, settings):
    """When DRIVE_SHARE_MEMBERS is False, no sharing or invitation calls are made."""
    settings.DRIVE_AUTH_MODE = "service_account"
    settings.DRIVE_SHARE_MEMBERS = False
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run(
        user=_make_user("alice@example.com"),
        members=[{"email": "bob@example.com"}],
    )

    DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.find_user_by_email.assert_not_called()
    mock_backend.share_with_user.assert_not_called()
    mock_backend.invite_by_email.assert_not_called()


# ---------------------------------------------------------------------------
# users_list_by_migrator.csv (shared users list: one email per line)
# ---------------------------------------------------------------------------


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_uploads_users_csv_when_workspace_has_members(mock_cls, tmp_path, settings):
    """export() uploads a users_list_by_migrator.csv that lists member emails only."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.create_file_item.return_value = {
        "id": "file-uuid",
        "policy": "https://s3.example.com/users_list_by_migrator.csv?sig=x",
    }
    captured = {}

    def capture_csv(_policy, path):
        if str(path).endswith("users_list_by_migrator.csv"):
            with open(path, encoding="utf-8") as csv_file:
                captured["lines"] = csv_file.read().splitlines()

    mock_backend.upload_to_s3.side_effect = capture_csv
    workspace = _make_run(
        members=[
            {"name": "Doe", "firstName": "Jean", "email": "jean@example.com"},
            {"name": "Martin", "firstName": "Alice", "email": "alice@example.com"},
        ]
    )

    DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.create_file_item.assert_any_call(
        "users_list_by_migrator.csv", parent_id="root-uuid", size=ANY, item_id=ANY
    )
    mock_backend.upload_to_s3.assert_any_call(
        "https://s3.example.com/users_list_by_migrator.csv?sig=x",
        str(tmp_path / "users_list_by_migrator.csv"),
    )
    assert captured["lines"] == ["jean@example.com", "alice@example.com"]


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_users_csv_removed_from_local_folder_after_upload(mock_cls, tmp_path, settings):
    """The temporary users_list_by_migrator.csv is cleaned up from the local folder after export."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.create_file_item.return_value = {
        "id": "file-uuid",
        "policy": "https://s3.example.com/users_list_by_migrator.csv?sig=x",
    }
    workspace = _make_run(
        members=[{"name": "Doe", "firstName": "Jean", "email": "jean@example.com"}]
    )

    DriveDestinationBackend().export(workspace, str(tmp_path))

    assert not (tmp_path / "users_list_by_migrator.csv").exists()


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_no_users_csv_uploaded_when_workspace_has_no_members(
    mock_cls, tmp_path, settings
):
    """No users_list_by_migrator.csv is created or uploaded when the workspace has no members."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run(members=[])

    DriveDestinationBackend().export(workspace, str(tmp_path))

    uploaded_names = [c.args[0] for c in mock_backend.create_file_item.call_args_list]
    assert "users_list_by_migrator.csv" not in uploaded_names


# ---------------------------------------------------------------------------
# Files rejected on upload
# ---------------------------------------------------------------------------


def _reject_one_file(destination, *args):  # pylint: disable=unused-argument
    """Stand-in for _upload_tree recording a file refused by Drive."""
    destination._upload_log.rejected.append(  # pylint: disable=protected-access
        RejectedFile("page.txt", "file_type_not_allowed", "file-uuid")
    )


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_hands_rejected_files_to_the_archive(
    mock_cls, tmp_path, settings, rejected_files_archive
):
    """export() hands the files Drive refused to the rejected files archive."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_cls.return_value.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()

    with patch.object(
        DriveDestinationBackend, "_upload_tree", autospec=True
    ) as upload_tree:
        upload_tree.side_effect = _reject_one_file
        destination = DriveDestinationBackend()
        destination.export(workspace, str(tmp_path))

    rejected_files_archive.assert_called_once_with(workspace, destination)
    rejected_files_archive.return_value.build.assert_called_once_with(
        str(tmp_path),
        [RejectedFile("page.txt", "file_type_not_allowed", "file-uuid")],
    )


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_builds_the_rejected_files_archive_before_the_mail(
    mock_cls, tmp_path, settings, rejected_files_archive, _patch_mails_manager
):
    """The archive exists when the mail, which links it, is sent."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_cls.return_value.create_folder.return_value = {"id": "root-uuid"}
    calls = []
    rejected_files_archive.return_value.build.side_effect = lambda *args: calls.append(
        "archive"
    )
    _patch_mails_manager.return_value.send_migration_mail.side_effect = (
        lambda *args: calls.append("mail")
    )

    DriveDestinationBackend().export(_make_run(), str(tmp_path))

    assert calls == ["archive", "mail"]


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_reports_no_rejection_when_drive_accepts_everything(
    mock_cls, tmp_path, settings, rejected_files_archive
):
    """A run without rejection still reports, to clear a previous run's archive."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_cls.return_value.create_folder.return_value = {"id": "root-uuid"}

    DriveDestinationBackend().export(_make_run(), str(tmp_path))

    assert not _recorded(rejected_files_archive)


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_reports_rejected_files_when_upload_fails(
    mock_cls, tmp_path, settings, rejected_files_archive
):
    """Files refused before a fatal upload error are still reported."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_cls.return_value.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()

    def reject_then_fail(destination, *args):
        _reject_one_file(destination)
        raise RuntimeError("boom")

    with patch.object(
        DriveDestinationBackend, "_upload_tree", autospec=True
    ) as upload_tree:
        upload_tree.side_effect = reject_then_fail
        with pytest.raises(RuntimeError):
            DriveDestinationBackend().export(workspace, str(tmp_path))

    assert len(_recorded(rejected_files_archive)) == 1


def _upload(sent, rejected):
    """Stand-in for _upload_tree sending the given paths, Drive refusing some."""

    def upload_tree(destination, *args):  # pylint: disable=unused-argument
        log = destination._upload_log  # pylint: disable=protected-access
        for path in sent:
            log.items[path] = f"id-{path}"
        for path in rejected:
            log.rejected.append(
                RejectedFile(path, "file_type_not_allowed", f"id-{path}")
            )

    return upload_tree


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_fails_when_drive_rejects_every_file(
    mock_cls, tmp_path, settings, rejected_files_archive
):
    """A migration where Drive refused every file fails instead of reporting success."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run(user=_make_user())

    with patch.object(
        DriveDestinationBackend, "_upload_tree", autospec=True
    ) as upload_tree:
        upload_tree.side_effect = _upload(["a.txt", "b.txt"], ["a.txt", "b.txt"])
        with pytest.raises(RuntimeError, match="All 2 file"):
            DriveDestinationBackend().export(workspace, str(tmp_path))

    assert len(_recorded(rejected_files_archive)) == 2
    mock_backend.find_user_by_email.assert_not_called()
    workspace.finish.assert_not_called()


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_succeeds_when_drive_rejects_some_files(mock_cls, tmp_path, settings):
    """One file sent is enough for the migration to succeed with its gaps listed."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_cls.return_value.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()

    with patch.object(
        DriveDestinationBackend, "_upload_tree", autospec=True
    ) as upload_tree:
        upload_tree.side_effect = _upload(["a.txt", "b.txt"], ["a.txt"])
        DriveDestinationBackend().export(workspace, str(tmp_path))

    workspace.finish.assert_called_once_with(MigrationRun.Status.SUCCESS)


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_ignores_the_generated_users_csv_when_checking_rejections(
    mock_cls, tmp_path, settings
):
    """The members CSV is not a source file: sending it does not count, nor does
    its rejection in a workspace without files."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_cls.return_value.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()
    csv_name = "users_list_by_migrator.csv"

    with patch.object(
        DriveDestinationBackend, "_upload_tree", autospec=True
    ) as upload_tree:
        upload_tree.side_effect = _upload([csv_name, "a.txt"], ["a.txt"])
        with pytest.raises(RuntimeError):
            DriveDestinationBackend().export(workspace, str(tmp_path))

        upload_tree.side_effect = _upload([csv_name], [csv_name])
        DriveDestinationBackend().export(workspace, str(tmp_path))

    workspace.finish.assert_called_once_with(MigrationRun.Status.SUCCESS)


def _drive_refusal(code):
    """Build the HTTPError Drive raises when it refuses a file."""
    response = MagicMock(status_code=400)
    response.json.return_value = {
        "type": "validation_error",
        "errors": [{"code": code, "detail": "Refused.", "attr": None}],
    }
    return HTTPError("400 Client Error", response=response)


def _upstream_block():
    """Build the HTTPError something in front of Drive (e.g. a WAF) raises."""
    response = MagicMock(status_code=403, text="<html>Request unsuccessful.</html>")
    response.json.side_effect = ValueError
    return HTTPError("403 Client Error", response=response)


def _mock_two_file_upload(mock_cls, tmp_path):
    """Two local files, each getting a Drive item named after it."""
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.create_file_item.side_effect = lambda name, parent_id, size, item_id: {
        "id": f"id-{name}",
        "policy": f"https://s3.example.com/{name}",
    }
    (tmp_path / "a.txt").write_bytes(b"a")
    (tmp_path / "b.txt").write_bytes(b"b")
    return mock_backend


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_file_refused_at_upload_ended_is_skipped(
    mock_cls, tmp_path, settings, rejected_files_archive
):
    """Drive refusing a file's content skips it: the next files are still sent."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = _mock_two_file_upload(mock_cls, tmp_path)
    mock_backend.notify_upload_ended.side_effect = [
        _drive_refusal("file_type_not_allowed"),
        None,
    ]
    workspace = _make_run()

    DriveDestinationBackend().export(workspace, str(tmp_path))

    assert mock_backend.notify_upload_ended.call_count == 2
    assert _recorded(rejected_files_archive) == [
        RejectedFile("a.txt", "file_type_not_allowed", "id-a.txt")
    ]
    workspace.finish.assert_called_once_with(MigrationRun.Status.SUCCESS)


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_file_refused_at_creation_is_skipped(
    mock_cls, tmp_path, settings, rejected_files_archive
):
    """A file refused at creation is listed with the id the migrator sent."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = _mock_two_file_upload(mock_cls, tmp_path)
    create = mock_backend.create_file_item.side_effect
    mock_backend.create_file_item.side_effect = [
        _drive_refusal("item_create_file_extension_not_allowed"),
        create("b.txt", parent_id="root-uuid", size=1, item_id=None),
    ]
    workspace = _make_run()

    DriveDestinationBackend().export(workspace, str(tmp_path))

    sent_id = mock_backend.create_file_item.call_args_list[0].kwargs["item_id"]
    assert _recorded(rejected_files_archive) == [
        RejectedFile("a.txt", "item_create_file_extension_not_allowed", sent_id)
    ]
    mock_backend.upload_to_s3.assert_called_once_with(
        "https://s3.example.com/b.txt", str(tmp_path / "b.txt")
    )


@pytest.mark.parametrize(
    "probed_folder", [{"id": "root-uuid"}, None], ids=["found", "not-found"]
)
@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_file_blocked_upstream_at_creation_is_skipped(
    mock_cls, probed_folder, tmp_path, settings, rejected_files_archive
):
    """A file whose creation is blocked in front of Drive is skipped once a
    payload-less request to its folder gets an answer from Drive, even a 404."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = _mock_two_file_upload(mock_cls, tmp_path)
    mock_backend.get_item.return_value = probed_folder
    create = mock_backend.create_file_item.side_effect
    mock_backend.create_file_item.side_effect = [
        _upstream_block(),
        create("b.txt", parent_id="root-uuid", size=1, item_id=None),
    ]
    workspace = _make_run()

    DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.get_item.assert_called_once_with("root-uuid")
    sent_id = mock_backend.create_file_item.call_args_list[0].kwargs["item_id"]
    assert _recorded(rejected_files_archive) == [
        RejectedFile("a.txt", "blocked_upstream", sent_id)
    ]
    mock_backend.upload_to_s3.assert_called_once_with(
        "https://s3.example.com/b.txt", str(tmp_path / "b.txt")
    )


@pytest.mark.parametrize(
    "probe_error",
    [_upstream_block(), Timeout(), RequestsConnectionError()],
    ids=["blocked", "timeout", "connection-error"],
)
@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_upstream_block_of_every_request_stops_the_upload(
    mock_cls, probe_error, tmp_path, settings, rejected_files_archive
):
    """A block the payload-less probe also gets (rate limit, IP reputation...)
    is not the file's: the creation error stops the migration instead of
    skipping every file."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = _mock_two_file_upload(mock_cls, tmp_path)
    blocked = _upstream_block()
    mock_backend.create_file_item.side_effect = blocked
    mock_backend.get_item.side_effect = probe_error
    workspace = _make_run()

    with pytest.raises(HTTPError) as excinfo:
        DriveDestinationBackend().export(workspace, str(tmp_path))

    assert excinfo.value is blocked

    assert mock_backend.create_file_item.call_count == 1
    assert not _recorded(rejected_files_archive)


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_upstream_block_at_upload_ended_stops_the_upload(
    mock_cls, tmp_path, settings, rejected_files_archive
):
    """upload-ended carries no file name: a block there is not the file's."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = _mock_two_file_upload(mock_cls, tmp_path)
    mock_backend.notify_upload_ended.side_effect = _upstream_block()
    workspace = _make_run()

    with pytest.raises(HTTPError):
        DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_backend.get_item.assert_not_called()
    assert not _recorded(rejected_files_archive)


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_other_drive_error_still_stops_the_upload(
    mock_cls, tmp_path, settings, rejected_files_archive
):
    """An error that is not a refusal of the file still stops the migration."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = _mock_two_file_upload(mock_cls, tmp_path)
    mock_backend.notify_upload_ended.side_effect = _drive_refusal(
        "item_upload_type_unavailable"
    )
    workspace = _make_run()

    with pytest.raises(HTTPError):
        DriveDestinationBackend().export(workspace, str(tmp_path))

    assert mock_backend.notify_upload_ended.call_count == 1
    assert not _recorded(rejected_files_archive)


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_logs_rejected_files_once_without_paths(mock_cls, tmp_path, settings):
    """Rejections are summed up in a single ERROR, with item ids and codes only."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_cls.return_value.create_folder.return_value = {"id": "root-uuid"}

    with (
        patch.object(
            DriveDestinationBackend, "_upload_tree", autospec=True
        ) as upload_tree,
        patch("core.destinations.drive.backend.logger") as mock_logger,
    ):
        upload_tree.side_effect = _upload(["a.txt", "b.txt"], ["a.txt"])
        DriveDestinationBackend().export(_make_run(), str(tmp_path))

    mock_logger.error.assert_called_once_with(
        "%s file(s) rejected on upload: %s",
        1,
        [("id-a.txt", "file_type_not_allowed")],
    )


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_logs_nothing_at_error_without_rejection(mock_cls, tmp_path, settings):
    """A run where Drive accepted every file produces no Sentry event."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_cls.return_value.create_folder.return_value = {"id": "root-uuid"}
    (tmp_path / "report.pdf").write_bytes(b"content")

    with patch("core.destinations.drive.backend.logger") as mock_logger:
        DriveDestinationBackend().export(_make_run(), str(tmp_path))

    mock_logger.error.assert_not_called()


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_logs_each_file_before_creating_it(mock_cls, tmp_path, settings):
    """Each upload is logged with its item id and size, before Drive is called."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    mock_backend.create_file_item.side_effect = RuntimeError("boom")
    (tmp_path / "report.pdf").write_bytes(b"content")

    with (
        patch("core.destinations.drive.backend.logger") as mock_logger,
        pytest.raises(RuntimeError),
    ):
        DriveDestinationBackend().export(_make_run(), str(tmp_path))

    item_id = mock_backend.create_file_item.call_args.kwargs["item_id"]
    uploaded = [c for c in mock_logger.info.call_args_list if "Upload" in c.args[0]]
    assert uploaded == [call("Uploading file %s (%s bytes)", item_id, 7)]


@pytest.mark.usefixtures("user_auth_mode")
@patch("core.destinations.drive.backend.make_user_drive_backend")
def test_user_token_mode_sets_status_success(mock_cls, tmp_path):
    """In user token modes, export() finishes the run as SUCCESS."""
    mock_backend = mock_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()

    DriveDestinationBackend().export(workspace, str(tmp_path))

    workspace.finish.assert_called_once_with(MigrationRun.Status.SUCCESS)


# ---------------------------------------------------------------------------
# Completion mail
# ---------------------------------------------------------------------------


@patch("core.destinations.drive.backend.DriveServiceAccountBackend")
def test_export_sends_drive_ready_mail(
    mock_backend_cls, tmp_path, settings, _patch_mails_manager
):
    """export() sends a 'drive_ready' migration mail to the user after upload."""
    settings.DRIVE_AUTH_MODE = "service_account"
    mock_backend = mock_backend_cls.return_value
    mock_backend.create_folder.return_value = {"id": "root-uuid"}
    workspace = _make_run()
    user = MagicMock()

    workspace.user = user
    DriveDestinationBackend().export(workspace, str(tmp_path))

    mock_send = _patch_mails_manager.return_value.send_migration_mail
    mock_send.assert_called_once()
    args, kwargs = mock_send.call_args
    assert args[:3] == (user, workspace, "drive_ready")
    assert str(args[3]["title"])
    assert kwargs == {}


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (
            "item_create_file_extension_not_allowed",
            "Extension de fichier non autorisée",
        ),
        ("file_type_not_allowed", "Type de fichier non autorisé"),
        ("file_size_exceeded", "Fichier trop volumineux"),
        ("file_size_mismatch", "Fichier corrompu pendant le transfert"),
        ("blocked_upstream", "Fichier bloqué en amont de Drive (ex. pare-feu)"),
        ("new_code", "Fichier refusé par La Suite Drive"),
    ],
)
def test_describe_rejection_explains_each_drive_code(code, reason):
    """Each known Drive code gets its own reason, an unknown one the default."""
    assert DriveDestinationBackend().describe_rejection(code) == reason


@pytest.mark.parametrize("rejection", list(FileRejection))
def test_every_file_rejection_has_a_reason(rejection):
    """A new FileRejection can't reach the CSV without its readable reason."""
    assert (
        DriveDestinationBackend().describe_rejection(rejection)
        != "Fichier refusé par La Suite Drive"
    )


# ---------------------------------------------------------------------------
# User account policy
# ---------------------------------------------------------------------------


def test_account_policy_is_none_in_service_account_mode(settings):
    """The service account creates the items: no user account is involved."""
    settings.DRIVE_AUTH_MODE = "service_account"
    settings.DRIVE_ACCOUNT_POLICY = "user_created"

    assert DriveDestinationBackend().get_account_policy() is AccountPolicy.NONE


@pytest.mark.usefixtures("user_auth_mode")
@pytest.mark.parametrize(
    "policy", [AccountPolicy.USER_CREATED, AccountPolicy.AUTO_CREATED]
)
def test_account_policy_follows_the_setting_in_user_token_mode(settings, policy):
    """In user token modes, DRIVE_ACCOUNT_POLICY says who creates the account."""
    settings.DRIVE_ACCOUNT_POLICY = policy.value

    assert DriveDestinationBackend().get_account_policy() is policy


def test_invalid_account_policy_falls_back_to_user_created(settings):
    """A mistyped setting must not break every page listing the destinations."""
    settings.DRIVE_AUTH_MODE = "user_token"
    settings.DRIVE_ACCOUNT_POLICY = "user-created"

    assert DriveDestinationBackend().get_account_policy() is AccountPolicy.USER_CREATED


def test_account_creation_url_is_the_drive_frontend(settings):
    """Logging in to Drive once creates the account."""
    settings.DRIVE_AUTH_MODE = "user_token"
    settings.DRIVE_ACCOUNT_POLICY = "user_created"
    settings.DRIVE_FRONTEND_URL = "https://fichiers.example.com"

    assert (
        DriveDestinationBackend().get_account_creation_url()
        == "https://fichiers.example.com"
    )


@pytest.mark.parametrize(
    "auth_mode, policy",
    [("user_token", "auto_created"), ("service_account", "user_created")],
)
def test_no_account_creation_url_when_the_user_creates_no_account(
    settings, auth_mode, policy
):
    """Only a destination the user must create their account on links to it."""
    settings.DRIVE_AUTH_MODE = auth_mode
    settings.DRIVE_ACCOUNT_POLICY = policy
    settings.DRIVE_FRONTEND_URL = "https://fichiers.example.com"

    assert DriveDestinationBackend().get_account_creation_url() is None


@pytest.mark.parametrize("me, expected", [({"id": "alice-uuid"}, True), (None, False)])
@patch("core.destinations.drive.backend.make_user_drive_backend")
def test_user_account_exists_asks_drive_with_the_user_token(mock_cls, me, expected):
    """The account exists when Drive knows the holder of the user's token."""
    user = MagicMock()
    mock_cls.return_value.get_me.return_value = me

    assert DriveDestinationBackend().user_account_exists(user) is expected
    mock_cls.assert_called_once_with(user)


@pytest.mark.django_db
def test_a_run_without_its_own_credential_does_not_use_the_user_login(settings):
    """A run with no Drive credential fails as expired, even when the user has
    logged in since: it never borrows another login."""
    settings.DRIVE_AUTH_MODE = "user_token"
    user = factories.UserFactory(
        oidc_access_token=encrypt_token("other-login"),
        oidc_refresh_token=encrypt_token("other-refresh"),
        oidc_token_expires_at=timezone.now() + timedelta(hours=1),
    )
    run = factories.MigrationRunFactory(user=user, destination_token=None)

    backend = DriveDestinationBackend()._make_backend(run)  # pylint: disable=protected-access

    with pytest.raises(DriveTokenExpired):
        backend.get_token()
