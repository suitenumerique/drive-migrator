"""Celery task queue settings."""

from configurations import values


class CeleryMixin:
    """Redis broker, django-db result backend and JSON (de)serialization."""

    CELERY_BROKER_URL = values.Value(
        "redis://redis:6379/0",
        environ_name="REDIS_URL",
        environ_prefix=None,
    )
    CELERY_BROKER_TRANSPORT_OPTIONS = values.DictValue({})
    CELERY_RESULT_BACKEND = "django-db"
    CELERY_CACHE_BACKEND = "django-cache"
    CELERY_TASK_SERIALIZER = "json"
    CELERY_RESULT_SERIALIZER = "json"
    CELERY_ACCEPT_CONTENT = ["json"]
    CELERY_RESULT_EXTENDED = True
    CELERY_TRACK_STARTED = True
    # Keep the LOGGING handlers in the workers instead of Celery's own
    CELERY_WORKER_HIJACK_ROOT_LOGGER = False
    # The admin organization refresh runs on its own queue. In Helm a
    # dedicated worker consumes it, so a long refresh neither waits behind a
    # migration nor holds the migration worker; in dev, celery-dev consumes
    # both queues. A worker started without -Q only consumes the default
    # "celery" queue and never picks these tasks up. The admin-sync worker
    # runs one task at a time: two refreshes by the same admin share one
    # portal session, so they must not run at once (see the Helm values).
    CELERY_TASK_ROUTES = {
        "core.processing.tasks.sync_organization_workspaces": {
            "queue": "admin-sync",
        },
    }
    # Queues of the dedicated worker pools, the choices of
    # Organization.celery_queue. Helm sets it from celeryDedicatedWorkers, so
    # only a queue that workers consume can be chosen.
    CELERY_DEDICATED_QUEUES = values.ListValue(
        [],
        environ_name="CELERY_DEDICATED_QUEUES",
        environ_prefix=None,
    )
