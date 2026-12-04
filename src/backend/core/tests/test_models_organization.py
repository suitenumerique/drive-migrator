"""Organization.from_external_id and User.administers."""

from unittest.mock import patch

import pytest

from core.factories import OrganizationFactory, UserFactory
from core.models import Organization

pytestmark = pytest.mark.django_db


def test_from_external_id_reads_the_row_a_concurrent_sync_created():
    """The loser of the unique constraint returns the winner's row."""
    winner = OrganizationFactory(source_id="12", name="Mairie")
    lookups = iter([None, winner])

    with patch.object(
        Organization,
        "_find_by_external_id",
        side_effect=lambda _id: next(lookups),
    ):
        organization = Organization.from_external_id("12", "", from_portal=True)

    assert organization == winner
    assert Organization.objects.count() == 1


def test_from_external_id_raises_when_the_conflicting_row_is_not_found():
    """A unique failure on another column is not swallowed."""
    OrganizationFactory(source_id="other", portal_id="12")

    with patch.object(Organization, "_find_by_external_id", return_value=None):
        with pytest.raises(Exception):  # noqa: B017
            Organization.from_external_id("12", "", from_portal=True)


def test_user_administers_only_its_organizations():
    user = UserFactory()
    mine = OrganizationFactory()
    mine.admins.add(user)

    assert user.administers(mine)
    assert not user.administers(OrganizationFactory())
    assert not user.administers(None)
