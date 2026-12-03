"""Migrations 0031 to 0033 must apply on a database that already holds runs."""

from datetime import timedelta

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

import pytest

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [
    ("core", "0030_extrataskinfo_has_integrity_check_passed"),
    ("django_celery_results", "0011_taskresult_periodic_task_name"),
]
AFTER = [("core", "0033_migrationrun_unique_in_progress")]


@pytest.fixture(name="executor")
def fixture_executor():
    """Leave the schema at the latest migration for the tests that follow."""
    executor = MigrationExecutor(connection)
    yield executor
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(executor.loader.graph.leaf_nodes())


def test_migrations_apply_on_populated_database(executor):
    """Copied rows, then constraints: PostgreSQL must accept both."""
    executor.migrate(BEFORE)
    old = executor.loader.project_state(BEFORE).apps
    user = old.get_model("core", "User").objects.create(
        admin_email="ada@example.com",
        resana_access_token="enc-access",
        oidc_access_token="oidc-access",
    )
    workspace = old.get_model("core", "Workspace").objects.create(
        source_id="ws-1",
        source_type="resana",
        title="Espace",
        status="SUCCESS",
        destination_statuses={"drive": "SUCCESS"},
        migration_user=user,
    )
    task_result_model = old.get_model("django_celery_results", "TaskResult")
    extra_model = old.get_model("core", "ExtraTaskInfo")
    for index, status in enumerate(["SUCCESS", "SUCCESS"]):
        task = task_result_model.objects.create(task_id=f"task-{index}", status=status)
        task_result_model.objects.filter(pk=task.pk).update(
            date_created=timezone.now() - timedelta(days=2 - index)
        )
        extra_model.objects.create(task_result=task, workspace=workspace, user=user)

    executor = MigrationExecutor(connection)
    executor.migrate(AFTER)

    new = executor.loader.project_state(AFTER).apps
    runs = new.get_model("core", "MigrationRun").objects.filter(
        workspace_id=workspace.pk
    )
    assert sorted(runs.values_list("status", "destination")) == [
        ("SUCCESS", ""),
        ("SUCCESS", "drive"),
    ]
    assert new.get_model("core", "Token").objects.filter(user_id=user.pk).count() == 2
