"""Tests for WorkspacesViewset: auth, download_archive and integrity."""

from unittest.mock import patch

import pytest
from django_celery_results.models import TaskResult
from rest_framework.test import APIClient

from core import factories
from core.models import ExtraTaskInfo, FeatureFlag, MigrationRun

pytestmark = pytest.mark.django_db


def test_list_workspaces_anonymous():
    """Anonymous users must not access the workspaces list."""
    client = APIClient()
    response = client.get("/api/v1.0/workspaces/")
    assert response.status_code == 401


def test_download_archive_anonymous():
    """Anonymous users must not be able to request a download URL."""
    workspace = factories.WorkspaceFactory()
    client = APIClient()
    response = client.get(f"/api/v1.0/workspaces/{workspace.id}/download_archive/")
    assert response.status_code == 401


def test_download_archive_other_user_workspace_not_found():
    """A workspace not owned by the requesting user must not be accessible."""
    user = factories.UserFactory()
    other_workspace = factories.WorkspaceFactory()
    client = APIClient()
    client.force_login(user)

    response = client.get(
        f"/api/v1.0/workspaces/{other_workspace.id}/download_archive/"
    )
    assert response.status_code == 404


def test_download_archive_authenticated_owner():
    """The owning authenticated user gets a presigned download URL."""
    run = factories.MigrationRunFactory(
        destination="archive",
        status="SUCCESS",
        destination_metadata={"s3_key": "ws.zip"},
    )
    user, workspace = run.user, run.workspace
    user.workspaces.add(workspace)
    client = APIClient()
    client.force_login(user)

    with patch(
        "core.api.views.workspaces.ArchiveManager.get_download_url"
    ) as mock_get_url:
        mock_get_url.return_value = "http://s3.example.com/ws.zip?token=abc"
        response = client.get(f"/api/v1.0/workspaces/{workspace.id}/download_archive/")

    assert response.status_code == 200
    assert response.json() == {"url": "http://s3.example.com/ws.zip?token=abc"}


# ---------------------------------------------------------------------------
# download_rejected_files
# ---------------------------------------------------------------------------


def _rejected_files_url(workspace, destination="drive"):
    return (
        f"/api/v1.0/workspaces/{workspace.id}/download_rejected_files/"
        f"?destination={destination}"
    )


def _owner_client(workspace, user=None):
    user = user or factories.UserFactory()
    user.workspaces.add(workspace)
    client = APIClient()
    client.force_login(user)
    return client


def test_download_rejected_files_anonymous():
    """Anonymous users must not be able to request a download URL."""
    workspace = factories.WorkspaceFactory()

    response = APIClient().get(_rejected_files_url(workspace))

    assert response.status_code == 401


def test_download_rejected_files_other_user_workspace_not_found():
    """A workspace not owned by the requesting user must not be accessible."""
    user = factories.UserFactory()
    other_workspace = factories.MigrationRunFactory(
        destination_metadata={"rejected_files_s3_key": "ws.zip"}
    ).workspace
    client = APIClient()
    client.force_login(user)

    response = client.get(_rejected_files_url(other_workspace))

    assert response.status_code == 404


@pytest.mark.parametrize("query", ["", "?destination=", "?destination=unknown"])
def test_download_rejected_files_requires_a_known_destination(query):
    """The destination whose refused files are wanted must be registered."""
    workspace = factories.WorkspaceFactory()

    response = _owner_client(workspace).get(
        f"/api/v1.0/workspaces/{workspace.id}/download_rejected_files/{query}"
    )

    assert response.status_code == 400


def test_download_rejected_files_not_found_without_zip():
    """No URL when the destination refused nothing in the last run."""
    run = factories.MigrationRunFactory(status="SUCCESS")

    response = _owner_client(run.workspace, run.user).get(
        _rejected_files_url(run.workspace)
    )

    assert response.status_code == 404


def test_download_rejected_files_authenticated_owner():
    """The owner gets a presigned URL of the destination's zip."""
    workspace = factories.WorkspaceFactory()
    run = factories.MigrationRunFactory(
        workspace=workspace,
        status="SUCCESS",
        destination_metadata={"rejected_files_s3_key": "ws.zip"},
    )

    with patch(
        "core.processing.rejected_files.ArchiveManager.get_presigned_url",
        return_value="http://s3.example.com/ws.zip?token=abc",
    ) as get_presigned_url:
        response = _owner_client(workspace, run.user).get(
            _rejected_files_url(workspace)
        )

    assert response.status_code == 200
    assert response.json() == {"url": "http://s3.example.com/ws.zip?token=abc"}
    get_presigned_url.assert_called_once_with("ws.zip")


@pytest.mark.parametrize(
    "destination, metadata, url",
    [
        ("archive", {"s3_key": "ws.zip"}, "download_archive/"),
        ("drive", {"rejected_files_s3_key": "ws.zip"}, None),
    ],
)
def test_download_refused_to_another_user_of_the_workspace(
    destination, metadata, url, monkeypatch
):
    """Another animator linked to the workspace can't download the files of a
    migration someone else launched, and is told why."""
    run = factories.MigrationRunFactory(
        destination=destination, status="SUCCESS", destination_metadata=metadata
    )
    signed = []
    monkeypatch.setattr(
        "core.processing.folder_helper.ArchiveManager.get_presigned_url",
        lambda _self, s3_key: signed.append(s3_key) or "http://s3/ws.zip",
    )
    path = (
        f"/api/v1.0/workspaces/{run.workspace_id}/{url}"
        if url
        else _rejected_files_url(run.workspace, destination)
    )

    response = _owner_client(run.workspace).get(path)

    assert response.status_code == 403
    assert response.json() == {"error_name": "NotMigrationLauncher"}
    assert not signed


# ---------------------------------------------------------------------------
# integrity field
# ---------------------------------------------------------------------------


def _run(workspace, task_id, report=None, check_passed=None):
    return ExtraTaskInfo.objects.create(
        task_result=TaskResult.objects.create(task_id=task_id),
        workspace=workspace,
        integrity_report=report or {},
        has_integrity_check_passed=check_passed,
    )


def _report(migrated, source, sent=None):
    return {
        "summary": {
            "migrated_files_count": migrated,
            "source_files_count": source,
            "sent_files_count": sent,
        },
        "files": [],
    }


def _get_workspace(workspace):
    user = factories.UserFactory()
    user.workspaces.add(workspace)
    client = APIClient()
    client.force_login(user)
    response = client.get(f"/api/v1.0/workspaces/{workspace.id}/")
    assert response.status_code == 200
    return response.json()


def test_workspace_integrity_is_null_without_run():
    """A workspace never migrated has no integrity information."""
    workspace = factories.WorkspaceFactory()

    assert _get_workspace(workspace)["integrity"] is None


def test_workspace_integrity_comes_from_the_latest_run():
    """The file counts and check result of the latest run are exposed."""
    workspace = factories.WorkspaceFactory()
    _run(workspace, "t-1", _report(3, 3), check_passed=True)
    _run(workspace, "t-2", _report(5, 7, sent=6), check_passed=False)

    assert _get_workspace(workspace)["integrity"] == {
        "migrated_files_count": 5,
        "source_files_count": 7,
        "sent_files_count": 6,
        "is_check_passed": False,
    }


def test_workspace_integrity_sent_count_is_null_without_checked_destination():
    """Without destination checked file by file, the sent count is unknown."""
    workspace = factories.WorkspaceFactory()
    _run(workspace, "t-1", _report(3, 3), check_passed=True)

    assert _get_workspace(workspace)["integrity"]["sent_files_count"] is None


def test_workspace_integrity_is_null_when_latest_run_has_no_report():
    """An older report is not shown for a run migrated without the check."""
    workspace = factories.WorkspaceFactory()
    _run(workspace, "t-1", _report(3, 3), check_passed=True)
    _run(workspace, "t-2")

    assert _get_workspace(workspace)["integrity"] is None


def test_workspace_integrity_leaves_out_a_cleared_run():
    """A cleared run is hidden: the report shown is that of the run before it."""
    workspace = factories.WorkspaceFactory()
    _run(workspace, "t-1", _report(3, 3), check_passed=True)
    cleared = _run(workspace, "t-2", _report(1, 3), check_passed=False)
    cleared.migration_run = factories.MigrationRunFactory(
        workspace=workspace, status="CLEARED"
    )
    cleared.save()

    assert _get_workspace(workspace)["integrity"]["migrated_files_count"] == 3


def test_list_workspaces_reads_integrity_without_extra_query_per_workspace(
    django_assert_max_num_queries,
):
    """The integrity information and the runs do not add one query per listed
    workspace."""
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)
    for index in range(3):
        workspace = factories.WorkspaceFactory()
        user.workspaces.add(workspace)
        _run(workspace, f"t-{index}", _report(1, 2), check_passed=True)
        factories.MigrationRunFactory(workspace=workspace, status="SUCCESS")

    # Session, count, page of workspaces, then their runs.
    with django_assert_max_num_queries(4):
        response = client.get("/api/v1.0/workspaces/")

    assert response.status_code == 200


def test_list_workspaces_is_ordered_by_status_then_title():
    """Workspaces are listed by status, then alphabetically ignoring case."""
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)
    for title, status in [
        ("beta", "SUCCESS"),
        ("Alpha", "SUCCESS"),
        ("gamma", "FAILURE"),
        ("delta", None),
    ]:
        workspace = factories.WorkspaceFactory(title=title)
        user.workspaces.add(workspace)
        if status:
            factories.MigrationRunFactory(workspace=workspace, status=status)

    response = client.get("/api/v1.0/workspaces/")

    assert [w["title"] for w in response.json()["results"]] == [
        "gamma",
        "delta",
        "Alpha",
        "beta",
    ]


def test_list_workspaces_shows_the_runs():
    """The listed values come from the latest run of each destination."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory()
    user.workspaces.add(workspace, factories.WorkspaceFactory())
    factories.MigrationRunFactory(
        workspace=workspace,
        destination="drive",
        status="PROCESSING",
        destination_metadata={"workspace_id": "root"},
        is_truncated=True,
    )
    client = APIClient()
    client.force_login(user)

    results = client.get("/api/v1.0/workspaces/").json()["results"]

    shown = {result["id"]: result for result in results}
    assert {
        key: shown[str(workspace.id)][key]
        for key in (
            "status",
            "destination_statuses",
            "destination_metadata",
            "is_truncated",
        )
    } == {
        "status": "PENDING",
        "destination_statuses": {"drive": "PENDING"},
        "destination_metadata": {"drive": {"workspace_id": "root"}},
        "is_truncated": True,
    }
    other = next(r for r in results if r["id"] != str(workspace.id))
    assert other["status"] == "NONE"
    assert other["destination_statuses"] == {}


@pytest.mark.parametrize("action", ["resana_error_details", "resana_retry"])
def test_resana_actions_need_a_resana_run(action):
    """Without a Resana run, there is no job to look at."""
    workspace = factories.MigrationRunFactory(destination="drive").workspace

    response = _owner_client(workspace).get(
        f"/api/v1.0/workspaces/{workspace.id}/{action}/"
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    "run_kwargs",
    [
        {"destination": "drive", "status": "SUCCESS"},
        {"destination": "archive", "status": "FAILURE"},
    ],
)
def test_download_archive_not_found_without_an_archive(run_kwargs):
    """No archive run, or one that uploaded no zip: 404, not a server error."""
    run = factories.MigrationRunFactory(**run_kwargs)

    response = _owner_client(run.workspace, run.user).get(
        f"/api/v1.0/workspaces/{run.workspace_id}/download_archive/"
    )

    assert response.status_code == 404


def test_download_archive_reads_the_archive_run(monkeypatch):
    """The archive URL is signed for the key of the latest archive run."""
    run = factories.MigrationRunFactory(
        destination="archive",
        status="SUCCESS",
        destination_metadata={"s3_key": "workspace.zip"},
    )
    signed = []
    monkeypatch.setattr(
        "core.processing.folder_helper.ArchiveManager.get_presigned_url",
        lambda _self, s3_key: signed.append(s3_key) or "http://s3/workspace.zip",
    )

    response = _owner_client(run.workspace, run.user).get(
        f"/api/v1.0/workspaces/{run.workspace_id}/download_archive/"
    )

    assert response.json() == {"url": "http://s3/workspace.zip"}
    assert signed == ["workspace.zip"]


@pytest.mark.parametrize("enabled", [True, False])
def test_a_failed_drive_migration_is_resumable_by_its_user_only(enabled):
    """The Drive folder of a failed run is not shared with the other users. The
    resumption is off until its flag is enabled."""
    FeatureFlag.objects.filter(name=FeatureFlag.Name.RESUME_FAILED_MIGRATIONS).update(
        is_active=enabled
    )
    starter, other = factories.UserFactory(), factories.UserFactory()
    workspace = factories.WorkspaceFactory()
    factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.FAILURE, user=starter
    )

    def is_resumable(user):
        user.workspaces.add(workspace)
        client = APIClient()
        client.force_login(user)
        return client.get(f"/api/v1.0/workspaces/{workspace.id}/").json()[
            "is_resumable"
        ]

    assert is_resumable(starter) is enabled
    assert is_resumable(other) is False


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize(
    ("destination", "by_starter", "blocker"),
    [
        ("drive", True, None),
        ("drive", False, "other_user"),
        ("archive", True, "not_drive"),
    ],
)
def test_why_a_failed_migration_is_not_resumable(
    enabled, destination, by_starter, blocker
):
    """Tells the dashboard why it greys out the resume button, once the
    resumption is on."""
    FeatureFlag.objects.filter(name=FeatureFlag.Name.RESUME_FAILED_MIGRATIONS).update(
        is_active=enabled
    )
    starter = factories.UserFactory()
    user = starter if by_starter else factories.UserFactory()
    workspace = factories.WorkspaceFactory()
    factories.MigrationRunFactory(
        workspace=workspace,
        status=MigrationRun.Status.FAILURE,
        destination=destination,
        user=starter,
    )
    user.workspaces.add(workspace)
    client = APIClient()
    client.force_login(user)

    response = client.get(f"/api/v1.0/workspaces/{workspace.id}/")

    assert response.json()["resume_blocker"] == (blocker if enabled else None)


def test_a_migration_not_failed_has_no_resume_blocker():
    run = factories.MigrationRunFactory(status=MigrationRun.Status.SUCCESS)
    run.user.workspaces.add(run.workspace)
    client = APIClient()
    client.force_login(run.user)

    response = client.get(f"/api/v1.0/workspaces/{run.workspace_id}/")

    assert response.json()["resume_blocker"] is None
