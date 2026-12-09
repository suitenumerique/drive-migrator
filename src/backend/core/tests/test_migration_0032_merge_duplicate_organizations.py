"""Migration 0032 merges each GED organization with its portal twin by name."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor

import pytest

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("core", "0031_organization_admin_reporting")]
AFTER = [("core", "0032_merge_duplicate_organizations")]


def test_migration_merges_organizations_with_a_unique_name():
    """A unique name pairs the rows; an ambiguous one is left to the syncs."""
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    apps = executor.loader.project_state(BEFORE).apps
    Organization = apps.get_model("core", "Organization")  # pylint: disable=invalid-name
    Workspace = apps.get_model("core", "Workspace")  # pylint: disable=invalid-name
    User = apps.get_model("core", "User")  # pylint: disable=invalid-name
    admin = User.objects.create(admin_email="admin@example.com")
    ged = Organization.objects.create(source_id="03-01-abc", name="Mairie")
    portal = Organization.objects.create(source_id="42", portal_id="42", name="Mairie")
    portal.admins.add(admin)
    space = Workspace.objects.create(source_id="02-01-a", organization=portal)
    Organization.objects.create(source_id="03-01-x", name="Homonyme")
    Organization.objects.create(source_id="03-01-y", name="Homonyme")
    Organization.objects.create(source_id="7", portal_id="7", name="Homonyme")
    Organization.objects.create(source_id="8", portal_id="8", name="Seule")

    executor = MigrationExecutor(connection)
    executor.migrate(AFTER)

    apps = executor.loader.project_state(AFTER).apps
    Organization = apps.get_model("core", "Organization")  # pylint: disable=invalid-name
    Workspace = apps.get_model("core", "Workspace")  # pylint: disable=invalid-name
    merged = Organization.objects.get(pk=ged.pk)
    assert merged.source_id == "03-01-abc"
    assert merged.portal_id == "42"
    assert list(merged.admins.values_list("pk", flat=True)) == [admin.pk]
    assert not Organization.objects.filter(pk=portal.pk).exists()
    assert Workspace.objects.get(pk=space.pk).organization_id == merged.pk
    assert Organization.objects.filter(name="Homonyme").count() == 3
    assert Organization.objects.filter(source_id="8").exists()
