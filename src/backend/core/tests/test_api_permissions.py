"""Permissions of the API views that do not declare their own checks."""

import pytest
from rest_framework.test import APIClient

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

