"""The items a Drive export saves, for a resumption to skip them."""

# pylint: disable=protected-access

from unittest.mock import ANY, MagicMock

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError

from core import factories
from core.backends.destination import MEMBERS_CSV_FILENAME
from core.destinations.drive.backend import DriveDestinationBackend, _UploadLog
from core.models import MigratedItem, MigrationRun

pytestmark = pytest.mark.django_db

FOLDER, FILE = MigratedItem.Kind.FOLDER, MigratedItem.Kind.FILE
CREATED, MIGRATED = MigratedItem.Status.CREATED, MigratedItem.Status.MIGRATED


@pytest.fixture(name="backend")
def fixture_backend():
    """Drive, whose items get an id named after them, not the one sent."""
    backend = MagicMock()
    backend.create_subfolder.side_effect = lambda title, parent_id: {
        "id": f"id-{title}"
    }
    backend.create_file_item.side_effect = lambda name, parent_id, size, item_id: {
        "id": f"id-{name}",
        "policy": f"https://s3.example.com/{name}",
    }
    return backend


@pytest.fixture(name="run")
def fixture_run():
    return factories.MigrationRunFactory()


def _upload(run, backend, tmp_path):
    """Send docs/a.txt and b.txt to Drive for run."""
    destination = DriveDestinationBackend()
    destination._upload_log = _UploadLog(
        workspace_id=run.workspace_id,
        backend=backend,
        run_id=run.id,
        source_ids={"docs/a.txt": "src-a", "b.txt": "src-b"},
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.txt").write_bytes(b"a")
    (tmp_path / "b.txt").write_bytes(b"b")
    destination._upload_tree(backend, str(tmp_path), "root-id")


def _items(run):
    return set(run.migrated_items.values_list("path", "kind", "item_id", "status"))


def test_an_upload_saves_the_source_id_of_each_file(run, backend, tmp_path):
    _upload(run, backend, tmp_path)

    assert set(run.migrated_items.values_list("path", "source_id")) == {
        ("docs", ""),
        ("docs/a.txt", "src-a"),
        ("b.txt", "src-b"),
    }


def test_an_upload_saves_each_folder_and_file_with_its_drive_id(run, backend, tmp_path):
    _upload(run, backend, tmp_path)

    assert _items(run) == {
        ("docs", FOLDER, "id-docs", MIGRATED),
        ("docs/a.txt", FILE, "id-a.txt", MIGRATED),
        ("b.txt", FILE, "id-b.txt", MIGRATED),
    }


def test_a_refused_file_stays_created(run, backend, tmp_path):
    """A resumption sends a refused file again."""
    response = MagicMock(status_code=400)
    response.json.return_value = {
        "type": "validation_error",
        "errors": [{"code": "file_type_not_allowed", "detail": "", "attr": None}],
    }
    backend.notify_upload_ended.side_effect = [
        None,
        HTTPError("400 Client Error", response=response),
    ]

    _upload(run, backend, tmp_path)

    assert ("docs/a.txt", FILE, "id-a.txt", CREATED) in _items(run)
    assert ("b.txt", FILE, "id-b.txt", MIGRATED) in _items(run)


def test_a_file_cut_midway_stays_created_with_its_drive_id(run, backend, tmp_path):
    """A resumption deletes it from Drive, then sends it again."""
    backend.upload_to_s3.side_effect = [None, RequestsConnectionError("cut")]

    with pytest.raises(RequestsConnectionError):
        _upload(run, backend, tmp_path)

    assert _items(run) == {
        ("b.txt", FILE, "id-b.txt", MIGRATED),
        ("docs", FOLDER, "id-docs", MIGRATED),
        ("docs/a.txt", FILE, "id-a.txt", CREATED),
    }


# ---------------------------------------------------------------------------
# Resumption
# ---------------------------------------------------------------------------


@pytest.fixture(name="resumption")
def fixture_resumption(monkeypatch, settings, backend):
    """A run resuming a failed run, which left docs/ and b.txt on Drive."""
    settings.DRIVE_AUTH_MODE = "service_account"
    settings.DRIVE_SHARE_MEMBERS = False
    monkeypatch.setattr(
        "core.destinations.drive.backend.DriveServiceAccountBackend", lambda: backend
    )
    monkeypatch.setattr("core.destinations.drive.backend.MailsManager", MagicMock())
    monkeypatch.setattr(
        "core.destinations.drive.backend.RejectedFilesArchive", MagicMock()
    )
    failed = factories.MigrationRunFactory(
        status=MigrationRun.Status.FAILURE,
        destination_metadata={"workspace_id": "root-id"},
        workspace__members=[{"email": "bob@example.com"}],
    )
    for path, kind, item_id in [
        ("docs", FOLDER, "id-docs"),
        ("b.txt", FILE, "id-b.txt"),
        (MEMBERS_CSV_FILENAME, FILE, "id-csv"),
    ]:
        MigratedItem.objects.create(
            run=failed, path=path, kind=kind, item_id=item_id, status=MIGRATED
        )
    return factories.MigrationRunFactory(
        workspace=failed.workspace,
        resumed_from=failed,
        status=MigrationRun.Status.PROCESSING,
    )


def test_a_resumption_sends_only_what_is_missing(resumption, backend, tmp_path):
    """It reuses the root and the folders on Drive, and does not send the
    members CSV again: b.txt, migrated, was not downloaded."""
    backend.get_item.return_value = {"id": "root-id"}
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.txt").write_bytes(b"a")

    DriveDestinationBackend().export(
        resumption, str(tmp_path), source_ids={"docs/a.txt": "src-a"}
    )

    backend.create_folder.assert_not_called()
    backend.create_subfolder.assert_not_called()
    backend.create_file_item.assert_called_once_with(
        "a.txt", parent_id="id-docs", size=1, item_id=ANY
    )
    resumption.refresh_from_db()
    assert resumption.destination_metadata == {"workspace_id": "root-id"}
    assert resumption.status == MigrationRun.Status.SUCCESS
    assert set(resumption.migrated_items.values_list("path", "source_id")) == {
        ("docs/a.txt", "src-a")
    }


def test_a_resumption_deletes_a_file_left_unfinished_before_sending_it_again(
    resumption, backend, tmp_path
):
    """Its item, left on Drive cut midway, would otherwise stay beside the new
    one, which Drive names a_01. Found by its source id: its local path may
    have changed since."""
    backend.get_item.return_value = {"id": "root-id"}
    MigratedItem.objects.create(
        run=resumption.resumed_from,
        path="docs/a-old.txt",
        kind=FILE,
        item_id="id-cut",
        source_id="src-a",
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.txt").write_bytes(b"a")
    calls = MagicMock()
    calls.attach_mock(backend.delete_item, "delete_item")
    calls.attach_mock(backend.create_file_item, "create_file_item")

    DriveDestinationBackend().export(
        resumption, str(tmp_path), source_ids={"docs/a.txt": "src-a"}
    )

    assert [name for name, _, _ in calls.mock_calls] == [
        "delete_item",
        "create_file_item",
    ]
    backend.delete_item.assert_called_once_with("id-cut")
    assert _items(resumption) == {("docs/a.txt", FILE, "id-a.txt", MIGRATED)}


def test_a_resumption_finds_a_folder_renamed_at_the_source(
    resumption, backend, tmp_path
):
    """The folder the resumed run created is found by its source id: the
    files go into it, beside those already migrated there."""
    backend.get_item.return_value = {"id": "root-id"}
    MigratedItem.objects.create(
        run=resumption.resumed_from,
        path="old name",
        kind=FOLDER,
        item_id="id-old-name",
        source_id="src-folder",
        status=MIGRATED,
    )
    (tmp_path / "new name").mkdir()
    (tmp_path / "new name" / "c.txt").write_bytes(b"c")

    DriveDestinationBackend().export(
        resumption,
        str(tmp_path),
        source_ids={"new name": "src-folder", "new name/c.txt": "src-c"},
    )

    backend.create_subfolder.assert_not_called()
    backend.create_file_item.assert_called_once_with(
        "c.txt", parent_id="id-old-name", size=1, item_id=ANY
    )


@pytest.mark.parametrize(
    "root", [None, {"id": "root-id", "deleted_at": "2026-12-16T10:00:00Z"}]
)
def test_a_resumption_fails_when_its_drive_folder_was_deleted(
    resumption, backend, tmp_path, root
):
    """Deleted, or in the trash, where Drive would still accept the files."""
    backend.get_item.return_value = root

    with pytest.raises(RuntimeError, match="was deleted"):
        DriveDestinationBackend().export(resumption, str(tmp_path))

    backend.create_folder.assert_not_called()


def test_a_resumption_fails_when_a_subfolder_was_put_in_the_trash(
    resumption, backend, tmp_path
):
    """Drive accepts files in its trash: sent there, they would be lost with
    those the resumed run migrated into the folder."""
    backend.get_item.side_effect = lambda item_id: {
        "id": item_id,
        "deleted_at": "2026-12-16T10:00:00Z" if item_id == "id-docs" else None,
    }
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.txt").write_bytes(b"a")

    with pytest.raises(RuntimeError, match="id-docs of the resumed migration"):
        DriveDestinationBackend().export(
            resumption, str(tmp_path), source_ids={"docs/a.txt": "src-a"}
        )

    backend.create_file_item.assert_not_called()


def test_the_files_a_resumed_run_migrated_are_not_extra_on_drive(
    resumption, backend, tmp_path
):
    """Only an item no run sent is reported as extra."""
    backend.get_item.return_value = {"id": "root-id"}
    backend.list_children.side_effect = lambda folder_id: {
        "root-id": [
            {"id": "id-b.txt", "title": "b.txt", "type": "file"},
            {"id": "id-csv", "title": MEMBERS_CSV_FILENAME, "type": "file"},
            {"id": "stray", "title": "stray.txt", "type": "file"},
        ],
    }.get(folder_id, [])
    destination = DriveDestinationBackend()
    destination.export(resumption, str(tmp_path))

    result = destination.check_integrity(
        resumption.workspace, str(tmp_path), wait_for_analysis=False
    )

    assert [item["item_id"] for item in result["extra"]] == ["stray"]
