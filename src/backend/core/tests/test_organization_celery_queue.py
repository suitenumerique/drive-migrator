"""Migrations of some organizations run on their dedicated worker pool."""

import pytest

from core import factories
from core.admin import OrganizationAdminForm
from core.api.views import workspaces_process
from core.api.views.workspaces_process import migration_queue, push_workspace_task

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def dedicated_queues(settings):
    settings.CELERY_DEDICATED_QUEUES = ["large-volumes"]


def test_workspace_without_organization_goes_to_shared_workers():
    workspace = factories.WorkspaceFactory()

    assert migration_queue(workspace) is None


def test_organization_without_queue_goes_to_shared_workers():
    workspace = factories.WorkspaceFactory(organization=factories.OrganizationFactory())

    assert migration_queue(workspace) is None


def test_organization_with_queue_goes_to_its_pool():
    workspace = factories.WorkspaceFactory(
        organization=factories.OrganizationFactory(celery_queue="large-volumes")
    )

    assert migration_queue(workspace) == "large-volumes"


def test_queue_without_workers_falls_back_to_shared_workers():
    workspace = factories.WorkspaceFactory(
        organization=factories.OrganizationFactory(celery_queue="removed-pool")
    )

    assert migration_queue(workspace) is None


def test_push_workspace_task_sends_export_to_the_pool(monkeypatch):
    workspace = factories.WorkspaceFactory(
        organization=factories.OrganizationFactory(celery_queue="large-volumes")
    )
    user = factories.UserFactory()
    task_result = factories.TaskResultFactory()
    calls = []

    class FakeResult:
        id = task_result.task_id

    def fake_apply_async(**options):
        calls.append(options)
        return FakeResult()

    monkeypatch.setattr(workspaces_process.export, "apply_async", fake_apply_async)

    push_workspace_task(workspace, user)

    assert len(calls) == 1
    assert calls[0]["queue"] == "large-volumes"
    assert calls[0]["kwargs"]["data"]["workspace"]["id"] == str(workspace.id)


def test_admin_form_offers_shared_workers_and_pools():
    form = OrganizationAdminForm(instance=factories.OrganizationFactory())

    assert [value for value, _ in form.fields["celery_queue"].choices] == [
        "",
        "large-volumes",
    ]


def test_admin_form_keeps_a_removed_pool_visible():
    organization = factories.OrganizationFactory(celery_queue="removed-pool")

    form = OrganizationAdminForm(instance=organization)

    assert "removed-pool" in [value for value, _ in form.fields["celery_queue"].choices]


def test_admin_form_rejects_an_unknown_queue():
    organization = factories.OrganizationFactory()
    data = {
        "source_id": organization.source_id,
        "name": organization.name,
        "celery_queue": "typo",
    }

    form = OrganizationAdminForm(data=data, instance=organization)

    assert not form.is_valid()
    assert "celery_queue" in form.errors
