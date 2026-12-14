"""Tests for feature flags enabled for chosen users."""

from django.contrib.auth.models import AnonymousUser

import pytest
from rest_framework.test import APIClient

from core import factories
from core.models import FeatureFlag
from core.utils import is_feature

pytestmark = pytest.mark.django_db


def _flag(is_active, users=()):
    flag = FeatureFlag.objects.create(
        name=FeatureFlag.Name.ALLOW_NEW_TASKS, is_active=is_active
    )
    flag.users.set(users)
    return flag


def test_values_for_listed_user_on_inactive_flag():
    """A user in the list gets the flag even when it is off for everyone."""
    user = factories.UserFactory()
    _flag(is_active=False, users=[user])
    assert FeatureFlag.values_for(user)[FeatureFlag.Name.ALLOW_NEW_TASKS] is True


def test_values_for_unlisted_user_on_inactive_flag():
    """Other users keep the global value."""
    _flag(is_active=False, users=[factories.UserFactory()])
    assert (
        FeatureFlag.values_for(factories.UserFactory())[
            FeatureFlag.Name.ALLOW_NEW_TASKS
        ]
        is False
    )


def test_values_for_any_user_on_active_flag():
    """An active flag is on for everyone, listed or not."""
    _flag(is_active=True)
    assert (
        FeatureFlag.values_for(factories.UserFactory())[
            FeatureFlag.Name.ALLOW_NEW_TASKS
        ]
        is True
    )


@pytest.mark.parametrize("user", [None, AnonymousUser()])
def test_values_for_without_user(user):
    """Without a signed-in user, only the global value counts."""
    _flag(is_active=False, users=[factories.UserFactory()])
    assert FeatureFlag.values_for(user)[FeatureFlag.Name.ALLOW_NEW_TASKS] is False


def test_values_for_missing_row_is_on():
    """A flag with no row is on, like is_feature() always did."""
    FeatureFlag.objects.all().delete()  # Some migrations create rows.
    assert all(FeatureFlag.values_for(factories.UserFactory()).values())


def test_is_feature_uses_the_user_list():
    """is_feature() resolves the flag for the given user."""
    user = factories.UserFactory()
    _flag(is_active=False, users=[user])

    assert is_feature(FeatureFlag.Name.ALLOW_NEW_TASKS, user) is True
    assert is_feature(FeatureFlag.Name.ALLOW_NEW_TASKS) is False


def test_is_feature_missing_row_stays_enabled():
    """A missing flag row still means enabled, with or without a user."""
    assert is_feature(FeatureFlag.Name.ALLOW_NEW_TASKS, factories.UserFactory())


def test_feature_flags_endpoint_resolves_for_signed_in_user():
    """The endpoint returns the values that apply to the signed-in user."""
    user = factories.UserFactory()
    _flag(is_active=False, users=[user])
    client = APIClient()

    client.force_login(factories.UserFactory())
    other = client.get("/api/v1.0/feature-flags").json()
    client.force_login(user)
    listed = client.get("/api/v1.0/feature-flags").json()

    assert other[FeatureFlag.Name.ALLOW_NEW_TASKS] is False
    assert listed[FeatureFlag.Name.ALLOW_NEW_TASKS] is True


@pytest.mark.parametrize("listed", [True, False])
def test_new_tasks_flag_resolved_for_user(listed):
    """The migration endpoint lets only listed users through allow-new-tasks."""
    user = factories.UserFactory()
    _flag(is_active=False, users=[user] if listed else [])
    client = APIClient()
    client.force_login(user)

    response = client.post(
        "/api/v1.0/workspaces/process", {"workspaces": {}}, format="json"
    )

    refused = b"FeatureNotEnabled" in response.content
    assert refused is not listed
