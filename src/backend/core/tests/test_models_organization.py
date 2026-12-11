"""Organization.from_external_id and User.administers."""

from unittest.mock import patch

from django.utils import timezone

import pytest

from core.factories import OrganizationFactory, UserFactory, WorkspaceFactory
from core.models import Organization

pytestmark = pytest.mark.django_db


def test_from_external_id_reads_the_row_a_concurrent_sync_created():
    """The loser of the unique constraint returns the winner's row."""
    winner = OrganizationFactory(source_id="12", name="Mairie")
    lookups = iter([None, winner])

    with patch.object(
        Organization,
        "find_by_external_id",
        side_effect=lambda _id: next(lookups),
    ):
        organization = Organization.from_external_id("12", "", from_portal=True)

    assert organization == winner
    assert Organization.objects.count() == 1


def test_from_external_id_raises_when_the_conflicting_row_is_not_found():
    """A unique failure on another column is not swallowed."""
    OrganizationFactory(source_id="other", portal_id="12")

    with patch.object(Organization, "find_by_external_id", return_value=None):
        with pytest.raises(Exception):  # noqa: B017
            Organization.from_external_id("12", "", from_portal=True)


def test_user_administers_only_its_organizations():
    user = UserFactory()
    mine = OrganizationFactory()
    mine.admins.add(user)

    assert user.administers(mine)
    assert not user.administers(OrganizationFactory())
    assert not user.administers(None)


def test_reconcile_gives_the_ged_id_to_the_portal_row():
    portal = OrganizationFactory(source_id="42", portal_id="42")

    kept = Organization.reconcile(portal, "03-01-abc")

    portal.refresh_from_db()
    assert kept == portal
    assert portal.source_id == "03-01-abc"
    assert portal.portal_id == "42"


def test_reconcile_merges_the_portal_row_into_the_ged_row():
    """The GED row is kept, takes the portal id, admins, workspaces and last_sync."""
    admin = UserFactory()
    ged = OrganizationFactory(source_id="03-01-abc", name="GED", last_sync=None)
    portal = OrganizationFactory(
        source_id="42",
        portal_id="42",
        name="Mairie",
        last_sync=timezone.now(),
    )
    portal.admins.add(admin)
    workspace = WorkspaceFactory(organization=portal)

    kept = Organization.reconcile(portal, "03-01-abc")

    ged.refresh_from_db()
    workspace.refresh_from_db()
    assert kept == ged
    assert not Organization.objects.filter(pk=portal.pk).exists()
    assert ged.portal_id == "42"
    assert ged.name == "Mairie"
    assert ged.last_sync == portal.last_sync
    assert list(ged.admins.all()) == [admin]
    assert workspace.organization == ged


def test_reconcile_leaves_rows_linked_to_other_ids():
    """A portal row with another GED id, or a GED row with another portal id, stays."""
    portal = OrganizationFactory(source_id="03-01-old", portal_id="42")
    assert Organization.reconcile(portal, "03-01-abc") == portal

    OrganizationFactory(source_id="03-01-xyz", portal_id="7")
    other = OrganizationFactory(source_id="43", portal_id="43")
    assert Organization.reconcile(other, "03-01-xyz") == other

    assert Organization.objects.count() == 3
    portal.refresh_from_db()
    assert portal.source_id == "03-01-old"


def test_user_finds_an_administered_organization_by_its_portal_id():
    """A page opened before a merge still names the organization by portal id."""
    user = UserFactory()
    organization = OrganizationFactory(source_id="03-01-abc", portal_id="42")
    organization.admins.add(user)

    assert user.get_administered_organization("42") == organization
    assert user.get_administered_organization("03-01-abc") == organization
    assert user.get_administered_organization("43") is None
