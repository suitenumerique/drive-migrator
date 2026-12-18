"""Tests for the resumption of a failed Drive migration (workspaces/<id>/resume/)."""

from unittest.mock import MagicMock

import pytest
from django_celery_results.models import TaskResult
from rest_framework.test import APIClient

from core import factories
from core.models import FeatureFlag, MigrationRun

pytestmark = pytest.mark.django_db


@pytest.fixture(name="queued_tasks")
def fixture_queued_tasks(monkeypatch, settings):
    """Replace the export task: record the data it is queued with."""
    settings.DRIVE_AUTH_MODE = "service_account"
    queued = []

    def delay(data):
        task_id = f"task-{len(queued)}"
        TaskResult.objects.create(task_id=task_id)
        queued.append(data)
        return MagicMock(id=task_id)

    monkeypatch.setattr(
        "core.api.views.workspaces_process.export", MagicMock(delay=delay)
    )
    return queued


@pytest.fixture(autouse=True)
def resume_enabled():
    """Off until enabled in the admin."""
    FeatureFlag.objects.filter(name=FeatureFlag.Name.RESUME_FAILED_MIGRATIONS).update(
        is_active=True
    )


@pytest.fixture(name="user")
def fixture_user():
    return factories.UserFactory()


@pytest.fixture(name="workspace")
def fixture_workspace(user):
    workspace = factories.WorkspaceFactory(source_type="osmose")
    user.workspaces.add(workspace)
    return workspace


def _resume(user, workspace):
    client = APIClient()
    client.force_login(user)
    return client.post(f"/api/v1.0/workspaces/{workspace.id}/resume/")


def test_resume_starts_a_run_resuming_the_failed_one(queued_tasks, user, workspace):
    failed = factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.FAILURE, user=user
    )

    response = _resume(user, workspace)

    assert response.status_code == 200
    run = workspace.current_migration_run()
    assert run.status == MigrationRun.Status.PENDING
    assert run.resumed_from == failed
    assert run.destination == "drive"
    assert run.user == user
    assert queued_tasks == [
        {
            "migration_run": {"id": str(run.id)},
            "workspace": {"id": str(workspace.id)},
            "user": {"id": str(user.id)},
        }
    ]


@pytest.mark.parametrize(
    "status,destination",
    [
        (None, None),
        (MigrationRun.Status.PENDING, "drive"),
        (MigrationRun.Status.SUCCESS, "drive"),
        (MigrationRun.Status.FAILURE, "archive"),
    ],
)
def test_resume_needs_a_failed_drive_run(
    queued_tasks, user, workspace, status, destination
):
    if status:
        factories.MigrationRunFactory(
            workspace=workspace, status=status, destination=destination, user=user
        )

    response = _resume(user, workspace)

    assert response.status_code == 403
    assert response.json()["error_name"] == "WorkspaceNotResumable"
    assert MigrationRun.objects.count() == (1 if status else 0)
    assert not queued_tasks


def test_resume_refuses_the_workspace_of_another_user(queued_tasks, workspace):
    factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.FAILURE
    )

    response = _resume(factories.UserFactory(), workspace)

    assert response.status_code == 404
    assert not queued_tasks


def test_resume_needs_new_tasks_to_be_allowed(queued_tasks, user, workspace):
    FeatureFlag.objects.create(name=FeatureFlag.Name.ALLOW_NEW_TASKS, is_active=False)
    factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.FAILURE, user=user
    )

    response = _resume(user, workspace)

    assert response.json()["error_name"] == "FeatureNotEnabled"
    assert not queued_tasks


def test_resume_is_left_to_the_user_of_the_failed_run(queued_tasks, user, workspace):
    """Another manager of the workspace has no access to its Drive folder."""
    factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.FAILURE
    )

    response = _resume(user, workspace)

    assert response.json()["error_name"] == "WorkspaceNotResumable"
    assert not queued_tasks


def test_resume_is_off_until_its_flag_is_enabled(queued_tasks, user, workspace):
    FeatureFlag.objects.filter(name=FeatureFlag.Name.RESUME_FAILED_MIGRATIONS).update(
        is_active=False
    )
    factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.FAILURE, user=user
    )

    response = _resume(user, workspace)

    assert response.json()["error_name"] == "FeatureNotEnabled"
    assert not queued_tasks
