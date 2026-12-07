"""Celery task queue settings."""

from configurations import values


class CeleryMixin:
    """Redis broker, django-db result backend and JSON (de)serialization."""

    CELERY_BROKER_URL = values.Value(
        "redis://redis:6379/0",
        environ_name="REDIS_URL",
        environ_prefix=None,
    )
    # Redis gives an unacknowledged message back to the queue after
    # visibility_timeout (1 hour by default). The worker reserves the next
    # export while it runs one: a migration longer than that timeout let a second
    # worker run that reserved export as well, at the same time.
    # Keep it above the longest migration.
    CELERY_BROKER_TRANSPORT_OPTIONS = values.DictValue(
        {"visibility_timeout": 48 * 60 * 60}
    )
    CELERY_RESULT_BACKEND = "django-db"
    CELERY_CACHE_BACKEND = "django-cache"
    CELERY_TASK_SERIALIZER = "json"
    CELERY_RESULT_SERIALIZER = "json"
    CELERY_ACCEPT_CONTENT = ["json"]
    CELERY_RESULT_EXTENDED = True
    CELERY_TRACK_STARTED = True
    # Keep the LOGGING handlers in the workers instead of Celery's own
    CELERY_WORKER_HIJACK_ROOT_LOGGER = False
