"""Cache lock that keeps one workspace sync per organization in flight.

The refresh runs in a Celery task, so two admins clicking "Actualiser" at once
would queue two tasks doing the same portal calls. The first click claims the
lock and queues the task; a click while it is held gets the same task id.
The row lock in sync_organization_workspaces() still serializes the writes if
the cache lock expires before the task ends.
"""

import uuid

from django.conf import settings
from django.core.cache import cache


def organization_sync_lock_key(source_id: str) -> str:
    """Cache key that holds the in-flight workspace sync of one organization."""
    return f"admin-org-sync:{source_id}"


def claim_organization_sync(source_id: str) -> tuple[str, bool]:
    """Reserve the sync of one organization.

    The first caller receives a new task id and True. A caller that arrives
    while the key is held receives that task id and False. The key expires
    after ADMIN_ORG_SYNC_TIMEOUT_SECONDS, so a lost worker cannot block the
    refresh forever.
    """
    task_id = uuid.uuid4().hex
    key = organization_sync_lock_key(source_id)
    ttl = settings.ADMIN_ORG_SYNC_TIMEOUT_SECONDS
    if not cache.add(key, task_id, timeout=ttl):
        held = cache.get(key)
        if held:
            return held, False
        # The key expired between add() and get(): take it.
        cache.set(key, task_id, timeout=ttl)
    # Outlives the lock, so the admin UI can still read the outcome of a
    # task that has just ended.
    cache.set(_task_key(task_id), source_id, timeout=2 * ttl)
    return task_id, True


def sync_task_organization(task_id: str) -> str | None:
    """The source_id whose sync `task_id` is, or None when unknown or expired."""
    return cache.get(_task_key(task_id))


def _task_key(task_id: str) -> str:
    """Cache key that maps a sync task id to its organization."""
    return f"admin-org-sync-task:{task_id}"


def release_organization_sync(source_id: str) -> None:
    """Drop the sync lock. A missing key is not an error."""
    cache.delete(organization_sync_lock_key(source_id))
