"""Resana spaces as the portal lists them, reconciled with GED rows.

The organization sync reads the portal, which knows a space by its numeric
id; the animator sync reads the GED, which knows it by uuid. These helpers
keep one Workspace row per space whichever sync ran first.
"""

import logging

from django.db import connection

import requests

from core.models import ExtraTaskInfo, Workspace

logger = logging.getLogger(__name__)

PORTAL_SOURCE_PREFIX = "portal:"


def fetch_members(members_client, portal_ids: list[str]) -> dict[str, list | None]:
    """Member lists by portal id, one call after the other. None when a call failed.

    Not parallel: _fetch_raw_members() first places the space in the shared
    portal session (consulter/{slug}), so concurrent calls could read the
    members of another space. The refresh runs in a Celery task, so the
    request timeout does not apply.
    """
    members_by_id = {}
    for portal_id in dict.fromkeys(portal_ids):
        try:
            members = members_client.list_workspace_members(portal_id)
        except (requests.RequestException, ValueError, KeyError, TypeError):
            logger.warning("Could not list members of portal workspace %s", portal_id)
            members = None
        members_by_id[portal_id] = members if isinstance(members, list) else None
    return members_by_id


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

    It first takes a transaction-level advisory lock on the portal id: an
    animator sync and an org refresh of the same new space would otherwise
    both find no row, both create one, and the second save would fail on
    the unique portal_id. The second caller now waits and finds the row the
    first one committed.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            [f"resana-portal-workspace:{portal_id}"],
        )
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
