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

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        """Store the tokens given as the former User columns (resana_*, oidc_*)
        as the Token of the user's login on that platform."""
        tokens = {
            backend: {
                field: kwargs.pop(argument)
                for argument, field in arguments.items()
                if argument in kwargs
            }
            for backend, arguments in _TOKEN_ARGUMENTS.items()
        }
        user = super()._create(model_class, *args, **kwargs)
        for backend, fields in tokens.items():
            extra_info = {
                key: fields.pop(key) for key in list(fields) if key in _EXTRA_INFO_KEYS
            }
            if any(fields.values()) or any(extra_info.values()):
                models.Token.objects.create(
                    user=user, backend=backend, extra_info=extra_info, **fields
                )
        return user


# UserFactory arguments named after the former User columns, by Token backend.
_TOKEN_ARGUMENTS = {
    models.Token.Backend.RESANA: {
        "resana_access_token": "access_token",
        "resana_refresh_token": "refresh_token",
        "resana_token_expires_at": "expires_at",
        "resana_session_id": "resana_session_id",
        "resana_csrf_token": "resana_csrf_token",
    },
    models.Token.Backend.DRIVE: {
        "oidc_access_token": "access_token",
        "oidc_refresh_token": "refresh_token",
        "oidc_token_expires_at": "expires_at",
    },
    models.Token.Backend.DRIVE_EXCHANGED: {
        "drive_exchanged_token": "access_token",
        "drive_exchanged_token_expires_at": "expires_at",
    },
}
_EXTRA_INFO_KEYS = {"resana_session_id", "resana_csrf_token"}


def latest_token(user, backend: str):
    """The Token of user's last login on backend, read again from the database."""
    return models.Token.objects.latest_for(user, backend)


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


def set_token(user, backend: str, **fields):
    """Change the Token of user's last login on backend, created if none, as
    the former User columns were changed: fields named after Token's, or after
    the keys of its extra_info."""
    token = latest_token(user, backend) or models.Token(user=user, backend=backend)
    for name, value in fields.items():
        if name in _EXTRA_INFO_KEYS:
            token.extra_info[name] = value
        else:
            setattr(token, name, value)
    token.save()
    return token
