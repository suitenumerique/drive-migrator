"""Migration 0041 drops the organizations the animator sync stored by GED id."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor

import pytest

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("core", "0040_featureflag_resume_failed_migrations")]
AFTER = [("core", "0041_drop_ged_duplicated_organizations")]


def test_migration_drops_only_the_ged_duplicates():
    """A GED row goes; portal rows and rows with an admin stay."""
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    apps = executor.loader.project_state(BEFORE).apps
    organization = apps.get_model("core", "Organization")
    workspace = apps.get_model("core", "Workspace")
    user = apps.get_model("core", "User").objects.create(admin_email="a@example.com")
    ged = organization.objects.create(source_id="03-01-abc", name="Mairie")
    portal = organization.objects.create(source_id="12", portal_id="12", name="Mairie")
    by_hand = organization.objects.create(source_id="hand", name="Main")
    by_hand.admins.add(user)
    linked = workspace.objects.create(
        source_id="ws-1", source_type="resana", organization=ged
    )
    workspace.objects.create(source_id="ws-2", source_type="resana", organization=ged)
    workspace.objects.create(
        source_id="ws-3", source_type="resana", organization=by_hand
    )

    executor = MigrationExecutor(connection)
    executor.migrate(AFTER)

    apps = executor.loader.project_state(AFTER).apps
    organization = apps.get_model("core", "Organization")
    assert set(organization.objects.values_list("pk", flat=True)) == {
        portal.pk,
        by_hand.pk,
    }
    assert (
        apps.get_model("core", "Workspace").objects.get(pk=linked.pk).organization_id
        is None
    )
