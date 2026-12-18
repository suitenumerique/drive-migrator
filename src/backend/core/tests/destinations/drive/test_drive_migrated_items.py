"""The items a Drive export saves, for a resumption to skip them."""

# pylint: disable=protected-access

from unittest.mock import MagicMock

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError

from core import factories
from core.destinations.drive.backend import DriveDestinationBackend, _UploadLog
from core.models import MigratedItem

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
    """A resumption sends it again."""
    backend.upload_to_s3.side_effect = [None, RequestsConnectionError("cut")]

    with pytest.raises(RequestsConnectionError):
        _upload(run, backend, tmp_path)

    assert _items(run) == {
        ("b.txt", FILE, "id-b.txt", MIGRATED),
        ("docs", FOLDER, "id-docs", MIGRATED),
        ("docs/a.txt", FILE, "id-a.txt", CREATED),
    }
