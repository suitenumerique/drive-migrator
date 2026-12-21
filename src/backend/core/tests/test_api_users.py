"""
Test users API endpoints in the core app.
"""
import pytest
from rest_framework.test import APIClient

from core import factories, models

pytestmark = pytest.mark.django_db


def test_api_users_retrieve_me_anonymous():
    """Anonymous users should not be allowed to list users."""
    factories.UserFactory.create_batch(2)
    client = APIClient()
    response = client.get("/api/v1.0/users/me/")
    assert response.status_code == 401
    assert response.json() == {
        "detail": "Authentication credentials were not provided."
    }


def test_api_users_retrieve_me_authenticated():
    """Authenticated users should be able to retrieve their own user via the "/users/me" path."""
    user = factories.UserFactory()

    client = APIClient()
    client.force_login(user)

    factories.UserFactory.create_batch(2)
    response = client.get(
        "/api/v1.0/users/me/",
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": str(user.id),
        "email": user.email,
    }


@pytest.mark.parametrize("authenticated", [False, True])
@pytest.mark.parametrize(
    "method,detail",
    [
        ("get", False),
        ("post", False),
        ("delete", False),
        ("get", True),
        ("put", True),
        ("patch", True),
        ("delete", True),
    ],
)
def test_api_users_only_me_is_routed(method, detail, authenticated):
    """Only /users/me/ exists: listing, reading, creating, updating or deleting
    users is not routed, so no user can read or change another one."""
    user = factories.UserFactory()
    other = factories.UserFactory()
    client = APIClient()
    if authenticated:
        client.force_login(user)
    url = f"/api/v1.0/users/{other.id!s}/" if detail else "/api/v1.0/users/"

    response = getattr(client, method)(url, {"email": "new@example.com"}, format="json")

    assert response.status_code == 404
    assert models.User.objects.count() == 2
    other.refresh_from_db()
    assert other.email != "new@example.com"
