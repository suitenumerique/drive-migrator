"""Resana spaces as the portal lists them, reconciled with GED rows.

The organization sync reads the portal, which knows a space by its numeric
id; the animator sync reads the GED, which knows it by uuid. These helpers
keep one Workspace row per space whichever sync ran first.
"""

import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor  # pylint: disable=no-name-in-module

import requests

from core.models import ExtraTaskInfo, Workspace

logger = logging.getLogger(__name__)

PORTAL_SOURCE_PREFIX = "portal:"

# The org sync runs inside a web request: one member call per workspace, one
# after the other, would outlast the server's timeout on a large organization.
_MEMBER_FETCH_WORKERS = 8


def fetch_members(members_client, portal_ids: list[str]) -> dict[str, list | None]:
    """Member lists by portal id, fetched in parallel. None when a call failed."""

    def fetch(portal_id: str) -> list | None:
        try:
            members = members_client.list_workspace_members(portal_id)
        except (requests.RequestException, ValueError, KeyError, TypeError):
            logger.warning("Could not list members of portal workspace %s", portal_id)
            return None
        return members if isinstance(members, list) else None

    unique_ids = list(dict.fromkeys(portal_ids))
    if not unique_ids:
        return {}
    with ThreadPoolExecutor(
        max_workers=min(_MEMBER_FETCH_WORKERS, len(unique_ids))
    ) as pool:
        # Each call gets a copy of the context so limited_retries() and the
        # request id set by the view still apply inside the worker threads.
        futures = {
            portal_id: pool.submit(contextvars.copy_context().run, fetch, portal_id)
            for portal_id in unique_ids
        }
    return {portal_id: future.result() for portal_id, future in futures.items()}


def is_placeholder(workspace: Workspace) -> bool:
    """True for a row the org sync created before the GED uuid was known."""
    return workspace.source_id.startswith(PORTAL_SOURCE_PREFIX)


def merge_placeholder(placeholder: Workspace, canonical: Workspace) -> None:
    """Move what a placeholder holds onto `canonical`, then delete it.

    Runs, user links, the organization, members and the lock are kept.
    ExtraTaskInfo cascades on delete, so the runs must move first or the
    migration history of the space is lost.

    The placeholder is deleted before the caller saves `canonical`: it
    frees the unique portal_id that `canonical` takes next.
    """
    ExtraTaskInfo.objects.filter(workspace=placeholder).update(workspace=canonical)
    canonical.user_set.add(*placeholder.user_set.all())
    if canonical.organization_id is None:
        canonical.organization_id = placeholder.organization_id
    if not canonical.members and placeholder.members:
        canonical.members = placeholder.members
    canonical.is_source_locked = (
        canonical.is_source_locked or placeholder.is_source_locked
    )
    placeholder.delete()


def canonical_portal_workspace(portal_id: str, ged_uuid: str | None):
    """Return the one row for this Resana space, or None to create it.

    With a GED uuid, the GED row wins, else a placeholder to adopt. Without
    one, the row that already holds the portal id wins. Other placeholders
    are merged into the winner so the admin list does not count the space
    twice. A real GED row is never deleted: when it still holds this portal
    id for another uuid, that stale id is cleared so the winner can take it.

    Call it inside a transaction: it deletes and updates rows before the
    caller saves the winner, and a failure in between must roll back.
    Both callers (synchronize() and the org sync) open one.
    """
    placeholder_id = f"{PORTAL_SOURCE_PREFIX}{portal_id}"
    ged_row = Workspace.objects.filter(source_id=ged_uuid).first() if ged_uuid else None
    portal_row = Workspace.objects.filter(portal_id=portal_id).first()
    placeholder = Workspace.objects.filter(source_id=placeholder_id).first()
    if ged_uuid:
        adoptable = portal_row if portal_row and is_placeholder(portal_row) else None
        candidates = (ged_row, placeholder, adoptable)
    else:
        candidates = (portal_row, placeholder)
    canonical = next((row for row in candidates if row is not None), None)

    others = {row.pk: row for row in (portal_row, placeholder) if row is not None}
    if canonical is not None:
        others.pop(canonical.pk, None)
    for row in others.values():
        if is_placeholder(row):
            # A placeholder always wins when there is no canonical row, so
            # canonical is set here.
            merge_placeholder(row, canonical)
        else:
            logger.warning(
                "Workspace %s held portal id %s now mapped to %s; clearing it",
                row.source_id,
                portal_id,
                ged_uuid,
            )
            Workspace.objects.filter(pk=row.pk).update(portal_id=None)
    return canonical
