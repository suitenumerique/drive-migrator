"""Permissions of the API views that do not declare their own checks."""

import pytest
from rest_framework.test import APIClient

from core import factories
from core.models import ResanaEmailMapping

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "url",
    [
        "/api/v1.0/feature-flags",
        "/api/v1.0/super-secret-error-test",
        "/api/v1.0/super-secret-resana-email-mapping?email=user@example.com",
    ],
)
def test_views_without_permission_refuse_anonymous(url):
    """The default permission asks for a signed-in user."""
    assert APIClient().get(url).status_code == 401


def test_migration_config_stays_public():
    """The migration config opts out of the default permission."""
    assert APIClient().get("/api/v1.0/migration-config").status_code == 200


@pytest.mark.parametrize("is_staff,expected", [(False, 403), (True, 200)])
def test_resana_email_mapping_is_staff_only(is_staff, expected):
    """Only staff may read the Resana mapping of an email."""
    ResanaEmailMapping.objects.create(
        domain="example.com", resana_organization_uuid="uuid-org-1"
    )
    client = APIClient()
    client.force_login(factories.UserFactory(is_staff=is_staff))

    response = client.get(
        "/api/v1.0/super-secret-resana-email-mapping?email=user@example.com"
    )

    assert response.status_code == expected


def test_resana_email_mapping_without_email_is_a_bad_request():
    """A missing email answers 400, not a server error."""
    client = APIClient()
    client.force_login(factories.UserFactory(is_staff=True))

    response = client.get("/api/v1.0/super-secret-resana-email-mapping")

    assert response.status_code == 400
    assert response.json() == {"email": "This query parameter is required."}
