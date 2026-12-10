"""Tests for the archive of the files a destination refused."""

import csv
import io
import zipfile
from unittest.mock import patch

import pytest

from core.backends.destination import (
    MEMBERS_CSV_FILENAME,
    AbstractDestinationBackend,
    DestinationRegistry,
    RejectedFile,
)
from core.factories import MigrationRunFactory, WorkspaceFactory
from core.processing.rejected_files import (
    REJECTED_FILES_CSV_NAME,
    RejectedFilesArchive,
)

pytestmark = pytest.mark.django_db


class FakeDestination(AbstractDestinationBackend):
    """Destination that can refuse files."""

    name = "fake"
    label = "Fake Destination"

    def export(self, run, local_folder_path):
        pass


class OtherDestination(FakeDestination):
    """Another destination of the same migration."""

    name = "other"
    label = "Other Destination"


@pytest.fixture(autouse=True)
def _destinations(settings):
    """Register the fake destinations, which the failed files CSV looks up."""
    settings.DESTINATION_BACKENDS = [
        f"{__name__}.FakeDestination",
        f"{__name__}.OtherDestination",
    ]
    DestinationRegistry.clear_cache()
    yield
    DestinationRegistry.clear_cache()


@pytest.fixture(name="uploaded")
def fixture_uploaded():
    """Capture what is sent to S3: {s3_key: {zip entry name: bytes}}."""
    uploaded = {}

    def upload_file(path, s3_key):
        with zipfile.ZipFile(path) as zip_file:
            uploaded[s3_key] = {
                info.filename: zip_file.read(info) for info in zip_file.infolist()
            }

    with patch(
        "core.processing.rejected_files.ArchiveManager.upload_file",
        side_effect=upload_file,
    ):
        yield uploaded


@pytest.fixture(name="local_folder")
def fixture_local_folder(tmp_path):
    """A local workspace folder holding two files, one of them in a subfolder."""
    folder = tmp_path / "workspace"
    (folder / "Hébergement").mkdir(parents=True)
    (folder / "Hébergement" / "plan.exe").write_bytes(b"exe")
    (folder / "big.iso").write_bytes(b"iso")
    (folder / "kept.txt").write_bytes(b"kept")
    return folder


def _fake_run(**kwargs):
    return MigrationRunFactory(destination="fake", **kwargs)


def test_build_records_the_rejections_in_upload_errors(local_folder, uploaded):  # pylint: disable=unused-argument
    """Each refused file is recorded with the destination that refused it."""
    run = _fake_run()

    RejectedFilesArchive(run, FakeDestination()).build(
        str(local_folder),
        [
            RejectedFile(path="big.iso", code="too_big", item_id="item-1"),
            RejectedFile(path="Hébergement/plan.exe", code="bad_ext"),
        ],
    )

    run.refresh_from_db()
    assert run.upload_errors == [
        {
            "destination": "fake",
            "path": "big.iso",
            "error": "too_big",
            "item_id": "item-1",
        },
        {"destination": "fake", "path": "Hébergement/plan.exe", "error": "bad_ext"},
    ]


def test_build_replaces_the_rejections_of_the_run(local_folder, uploaded):  # pylint: disable=unused-argument
    """Building again replaces what the run recorded."""
    run = _fake_run(
        upload_errors=[{"destination": "fake", "path": "old.txt", "error": "old"}]
    )

    RejectedFilesArchive(run, FakeDestination()).build(
        str(local_folder), [RejectedFile(path="big.iso", code="too_big")]
    )

    run.refresh_from_db()
    assert run.upload_errors == [
        {"destination": "fake", "path": "big.iso", "error": "too_big"},
    ]


def test_build_uploads_a_zip_of_the_refused_files(local_folder, uploaded):
    """The zip holds the refused files at their path, but not the accepted ones."""
    run = _fake_run()

    RejectedFilesArchive(run, FakeDestination()).build(
        str(local_folder),
        [
            RejectedFile(path="big.iso", code="too_big"),
            RejectedFile(path="Hébergement/plan.exe", code="bad_ext"),
        ],
    )

    key = f"workspace_{run.workspace_id}_rejected_fake.zip"
    entries = uploaded[key]
    assert entries["big.iso"] == b"iso"
    assert entries["Hébergement/plan.exe"] == b"exe"
    assert "kept.txt" not in entries


def test_build_adds_the_failed_files_csv_to_the_zip(local_folder, uploaded):
    """The zip carries the CSV listing every file the migration left behind."""
    run = _fake_run(
        download_errors=[
            {"id": "1", "name": "lost.pdf", "path": "lost.pdf", "error": "boom"}
        ]
    )

    RejectedFilesArchive(run, FakeDestination()).build(
        str(local_folder), [RejectedFile(path="big.iso", code="too_big")]
    )

    entries = uploaded[f"workspace_{run.workspace_id}_rejected_fake.zip"]
    assert REJECTED_FILES_CSV_NAME == "fichiers-non-migres.csv"
    content = entries[REJECTED_FILES_CSV_NAME].decode("utf-8-sig")
    paths = [row[0] for row in csv.reader(io.StringIO(content), delimiter=";")]
    assert paths == ["Chemin", "lost.pdf", "big.iso"]


def test_build_stores_the_files_without_recompressing(local_folder):
    """Refused files are often big and already compressed (pdf, docx, media):
    deflating them again would only cost time and disk."""
    run = _fake_run()
    compress_types = {}

    def upload_file(path, s3_key):  # pylint: disable=unused-argument
        with zipfile.ZipFile(path) as zip_file:
            compress_types.update(
                {info.filename: info.compress_type for info in zip_file.infolist()}
            )

    with patch(
        "core.processing.rejected_files.ArchiveManager.upload_file",
        side_effect=upload_file,
    ):
        RejectedFilesArchive(run, FakeDestination()).build(
            str(local_folder), [RejectedFile(path="big.iso", code="too_big")]
        )

    assert compress_types["big.iso"] == zipfile.ZIP_STORED


def test_build_leaves_out_the_members_csv(local_folder, uploaded):
    """The members listing is a migrator file, not one of the user's: a refusal
    of it is neither listed nor archived."""
    (local_folder / MEMBERS_CSV_FILENAME).write_bytes(b"members")
    run = _fake_run()

    RejectedFilesArchive(run, FakeDestination()).build(
        str(local_folder), [RejectedFile(path=MEMBERS_CSV_FILENAME, code="bad_ext")]
    )

    run.refresh_from_db()
    assert run.upload_errors == []
    assert not uploaded


def test_build_skips_refused_files_missing_locally(local_folder, uploaded):
    """A refused file no longer on disk is still recorded but left out of the zip."""
    run = _fake_run()

    RejectedFilesArchive(run, FakeDestination()).build(
        str(local_folder),
        [
            RejectedFile(path="big.iso", code="too_big"),
            RejectedFile(path="gone.txt", code="too_big"),
        ],
    )

    run.refresh_from_db()
    assert [error["path"] for error in run.upload_errors] == [
        "big.iso",
        "gone.txt",
    ]
    entries = uploaded[f"workspace_{run.workspace_id}_rejected_fake.zip"]
    assert "gone.txt" not in entries


def test_build_stores_the_s3_key_next_to_the_destination_metadata(
    local_folder,
    uploaded,  # pylint: disable=unused-argument
):
    """The key is added to the run metadata, without dropping the rest."""
    run = _fake_run(destination_metadata={"root_id": "r-1"})

    RejectedFilesArchive(run, FakeDestination()).build(
        str(local_folder), [RejectedFile(path="big.iso", code="too_big")]
    )

    run.refresh_from_db()
    assert run.destination_metadata == {
        "root_id": "r-1",
        "rejected_files_s3_key": f"workspace_{run.workspace_id}_rejected_fake.zip",
    }


def test_build_removes_the_local_zip(local_folder, uploaded, settings, tmp_path):  # pylint: disable=unused-argument
    """The zip is only kept on S3, not in the work dir."""
    settings.APP_WORK_DIR = str(tmp_path / "work")
    run = _fake_run()

    RejectedFilesArchive(run, FakeDestination()).build(
        str(local_folder), [RejectedFile(path="big.iso", code="too_big")]
    )

    assert not list((tmp_path / "work").glob("*.zip"))


def test_build_without_rejection_uploads_nothing(local_folder, uploaded):
    """No zip and no key when the destination accepted every file."""
    run = _fake_run(
        destination_metadata={"root_id": "r-1", "rejected_files_s3_key": "stale.zip"},
        upload_errors=[{"destination": "fake", "path": "old.txt", "error": "old"}],
    )

    RejectedFilesArchive(run, FakeDestination()).build(str(local_folder), [])

    run.refresh_from_db()
    assert not uploaded
    assert run.upload_errors == []
    assert run.destination_metadata == {"root_id": "r-1"}


def test_build_still_records_the_rejections_when_s3_fails(
    local_folder, settings, tmp_path
):
    """S3 being down only costs the zip: the migration and its listing go on."""
    settings.APP_WORK_DIR = str(tmp_path / "work")
    run = _fake_run()

    with patch(
        "core.processing.rejected_files.ArchiveManager.upload_file",
        side_effect=RuntimeError("S3 down"),
    ):
        RejectedFilesArchive(run, FakeDestination()).build(
            str(local_folder), [RejectedFile(path="big.iso", code="too_big")]
        )

    run.refresh_from_db()
    assert run.upload_errors == [
        {"destination": "fake", "path": "big.iso", "error": "too_big"}
    ]
    assert run.destination_metadata == {}
    assert not list((tmp_path / "work").glob("*.zip"))


def test_build_still_records_the_rejections_when_the_work_dir_fails(local_folder):
    """A full or read-only disk only costs the zip, like S3 being down."""
    run = _fake_run()

    with patch(
        "core.processing.rejected_files.os.makedirs",
        side_effect=OSError("Read-only file system"),
    ):
        RejectedFilesArchive(run, FakeDestination()).build(
            str(local_folder), [RejectedFile(path="big.iso", code="too_big")]
        )

    run.refresh_from_db()
    assert run.upload_errors == [
        {"destination": "fake", "path": "big.iso", "error": "too_big"}
    ]
    assert run.destination_metadata == {}


def test_clear_previous_runs_deletes_the_zips_of_earlier_runs():
    """The zips of the earlier runs of the workspace are deleted from S3 and
    unlinked from their run; other workspaces are left alone."""
    workspace = WorkspaceFactory()
    fake_run = _fake_run(
        workspace=workspace,
        status="FAILURE",
        destination_metadata={"root_id": "r-1", "rejected_files_s3_key": "fake.zip"},
    )
    other_run = MigrationRunFactory(
        workspace=workspace,
        destination="other",
        status="SUCCESS",
        destination_metadata={"rejected_files_s3_key": "other.zip"},
    )
    elsewhere = _fake_run(destination_metadata={"rejected_files_s3_key": "else.zip"})
    new_run = _fake_run(workspace=workspace)

    with patch(
        "core.processing.rejected_files.ArchiveManager.delete_file"
    ) as delete_file:
        RejectedFilesArchive.clear_previous_runs(new_run)

    assert sorted(call.args[0] for call in delete_file.call_args_list) == [
        "fake.zip",
        "other.zip",
    ]
    for run in (fake_run, other_run, elsewhere):
        run.refresh_from_db()
    assert fake_run.destination_metadata == {"root_id": "r-1"}
    assert other_run.destination_metadata == {}
    assert elsewhere.destination_metadata == {"rejected_files_s3_key": "else.zip"}


def test_clear_previous_runs_deletes_the_zip_of_an_earlier_attempt_of_the_run():
    """A retried run no longer links the zip of its failed attempt, in the
    database and on the instance the export goes on saving."""
    run = _fake_run(
        status="PENDING",
        destination_metadata={"root_id": "r-1", "rejected_files_s3_key": "fake.zip"},
    )

    with patch(
        "core.processing.rejected_files.ArchiveManager.delete_file"
    ) as delete_file:
        RejectedFilesArchive.clear_previous_runs(run)

    delete_file.assert_called_once_with("fake.zip")
    assert run.destination_metadata == {"root_id": "r-1"}
    run.refresh_from_db()
    assert run.destination_metadata == {"root_id": "r-1"}


def test_clear_previous_runs_still_unlinks_the_zips_when_s3_fails():
    """S3 being down must not stop a new run from starting."""
    workspace = WorkspaceFactory()
    earlier = _fake_run(
        workspace=workspace,
        status="FAILURE",
        destination_metadata={"rejected_files_s3_key": "fake.zip"},
    )

    with patch(
        "core.processing.rejected_files.ArchiveManager.delete_file",
        side_effect=RuntimeError("S3 down"),
    ):
        RejectedFilesArchive.clear_previous_runs(_fake_run(workspace=workspace))

    earlier.refresh_from_db()
    assert earlier.destination_metadata == {}


def test_clear_previous_runs_without_zip_touches_nothing():
    """No S3 call when no earlier run left a zip."""
    workspace = WorkspaceFactory()
    _fake_run(
        workspace=workspace,
        status="FAILURE",
        destination_metadata={"root_id": "r-1"},
    )

    with patch(
        "core.processing.rejected_files.ArchiveManager.delete_file"
    ) as delete_file:
        RejectedFilesArchive.clear_previous_runs(_fake_run(workspace=workspace))

    delete_file.assert_not_called()


def test_get_download_url_signs_the_zip_of_the_run():
    """The URL points at the zip of the given run."""
    run = _fake_run(destination_metadata={"rejected_files_s3_key": "fake.zip"})

    with patch(
        "core.processing.rejected_files.ArchiveManager.get_presigned_url",
        return_value="http://s3/fake.zip?sig=1",
    ) as get_presigned_url:
        url = RejectedFilesArchive.get_download_url(run)

    assert url == "http://s3/fake.zip?sig=1"
    get_presigned_url.assert_called_once_with("fake.zip")


@pytest.mark.parametrize("has_run", [True, False])
def test_get_download_url_is_none_without_zip(has_run):
    """No URL when the destination refused nothing, or never ran."""
    run = _fake_run() if has_run else None

    assert RejectedFilesArchive.get_download_url(run) is None
