# ruff: noqa: S311
"""
Core application factories
"""
from django.conf import settings
from django.contrib.auth.hashers import make_password

import factory.fuzzy
from celery import states
from django_celery_results.models import TaskResult

from core import models


class UserFactory(factory.django.DjangoModelFactory):
    """A factory to random users for testing purposes."""

    class Meta:
        model = models.User

    sub = factory.Sequence(lambda n: f"user{n!s}")
    email = factory.Faker("email")
    language = factory.fuzzy.FuzzyChoice([lang[0] for lang in settings.LANGUAGES])
    password = make_password("password")
    oidc_access_token = ""
    oidc_refresh_token = ""
    oidc_token_expires_at = None
    drive_exchanged_token = ""
    drive_exchanged_token_expires_at = None
    resana_access_token = ""
    resana_refresh_token = ""
    resana_token_expires_at = None


class OrganizationFactory(factory.django.DjangoModelFactory):
    """An organization created by hand, as in the Django admin."""

    class Meta:
        model = models.Organization

    source_id = factory.Sequence(lambda n: f"org-{n}")
    name = factory.Faker("company")
    last_sync = None


class WorkspaceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = models.Workspace

    title = factory.Faker("bs")
    source_id = factory.Faker("uuid4")
    source_type = "osmose"


class TaskResultFactory(factory.django.DjangoModelFactory):
    """A Celery task result, pending as push_workspace_task leaves it."""

    class Meta:
        model = TaskResult

    task_id = factory.Faker("uuid4")
    task_name = "core.processing.tasks.export"
    status = states.PENDING


class ExtraTaskInfoFactory(factory.django.DjangoModelFactory):
    """A migration of a workspace by a user, as push_workspace_task records it."""

    class Meta:
        model = models.ExtraTaskInfo

    task_result = factory.SubFactory(TaskResultFactory)
    workspace = factory.SubFactory(WorkspaceFactory)
    user = factory.SubFactory(UserFactory)


class TokenFactory(factory.django.DjangoModelFactory):
    """A stored credential. Values stand for encrypt_token ciphertext."""

    class Meta:
        model = models.Token

    user = factory.SubFactory(UserFactory)
    backend = "drive"
    access_token = factory.Sequence(lambda n: f"enc-access-{n}")
    refresh_token = factory.Sequence(lambda n: f"enc-refresh-{n}")


class MigrationRunFactory(factory.django.DjangoModelFactory):
    """A migration run to Drive, PENDING unless a status is given."""

    class Meta:
        model = models.MigrationRun

    workspace = factory.SubFactory(WorkspaceFactory)
    user = factory.SubFactory(UserFactory)
    destination = "drive"
