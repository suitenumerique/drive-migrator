"""Resana spaces as the portal lists them, reconciled with GED rows.

The organization sync reads the portal, which knows a space by its numeric
id; the animator sync reads the GED, which knows it by uuid. These helpers
keep one Workspace row per space whichever sync ran first.
"""

import html
import logging
from collections import Counter

from django.db import DatabaseError, connection, transaction
from django.utils import timezone

import requests
import structlog

from core.models import ExtraTaskInfo, MigrationRun, Workspace

logger = logging.getLogger(__name__)
struct_logger = structlog.get_logger(__name__)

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
    ExtraTaskInfo and MigrationRun cascade on delete, so the runs must move
    first or the migration history of the space is lost. A space has a single
    run in progress: when both have one, the placeholder's is cleared.

    The placeholder is deleted before the caller saves `canonical`: it
    frees the unique portal_id that `canonical` takes next.
    """
    ExtraTaskInfo.objects.filter(workspace=placeholder).update(workspace=canonical)
    if MigrationRun.objects.in_progress().filter(workspace=canonical).exists():
        cleared = (
            MigrationRun.objects.in_progress()
            .filter(workspace=placeholder)
            .update(status=MigrationRun.Status.CLEARED, updated_at=timezone.now())
        )
        if cleared:
            # The canonical row keeps its own run in progress.
            struct_logger.warning(
                "placeholder_run_cleared",
                placeholder_id=str(placeholder.pk),
                canonical_id=str(canonical.pk),
            )
    MigrationRun.objects.filter(workspace=placeholder).update(workspace=canonical)
    canonical.user_set.add(*placeholder.user_set.all())
    if canonical.organization_id is None:
        canonical.organization_id = placeholder.organization_id
    if not canonical.members and placeholder.members:
        canonical.members = placeholder.members
    canonical.is_source_locked = (
        canonical.is_source_locked or placeholder.is_source_locked
    )
    placeholder.delete()


def portal_entry_title(entry: dict, portal_id: str) -> str:
    """The space name of a portal entry, HTML entities decoded."""
    return html.unescape(str(entry.get("nom") or portal_id))


def unlinked_ged_uuids(
    entries: list[tuple[str, dict]],
    uuid_by_slug: dict[str, str],
    members_by_id: dict[str, list | None],
) -> dict[str, str]:
    """GED uuid by portal id, for spaces whose GED row has no portal id yet.

    Rows stored before portal ids were have none, so an org sync that cannot
    read the uuid (the admin is not a member) would add a placeholder next
    to them and the migration history would stay on the GED row. `entries`
    holds every space of the organization as (portal id, portal entry);
    only those missing from `uuid_by_slug` are looked up, but every title
    counts to spot homonyms.

    A migrated space is matched exactly: begin_export() stored its portal id
    in source_lock_state["slug"]. Otherwise a row matches when it has the
    same title and one of its users is a member of the space. A title
    listed twice in `entries`, or a match on two rows, links nothing:
    a wrong link would show a migration on the wrong space.
    """
    unlinked = Workspace.objects.filter(portal_id__isnull=True).exclude(
        source_id__startswith=PORTAL_SOURCE_PREFIX
    )
    titles = {
        portal_id: portal_entry_title(entry, portal_id) for portal_id, entry in entries
    }
    title_counts = Counter(titles.values())
    found = {}
    for portal_id, title in titles.items():
        if portal_id in uuid_by_slug:
            continue
        rows = list(unlinked.filter(source_lock_state__slug=portal_id)[:2])
        emails = {
            str(member.get("email") or "").lower()
            for member in members_by_id.get(portal_id) or []
            if isinstance(member, dict) and member.get("email")
        }
        if not rows and title_counts[title] == 1 and emails:
            rows = [
                row
                for row in unlinked.filter(title=title).prefetch_related("user_set")
                # A row migrated as another portal space is that space.
                if (row.source_lock_state or {}).get("slug") in (None, portal_id)
                and any(user.email.lower() in emails for user in row.user_set.all())
            ]
        if len(rows) == 1:
            found[portal_id] = rows[0].source_id
        elif rows:
            logger.warning(
                "Several unlinked workspaces match portal workspace %s; "
                "linking none",
                portal_id,
            )
    return found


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


def remember_portal_id(workspace: Workspace, portal_id: str) -> None:
    """Store the portal id a migration found on `workspace`, its GED row.

    A row stored before portal ids were has none: an org sync would then
    add a placeholder for the space and show it as never migrated. The
    placeholder is merged here, as the animator sync would do. `workspace`
    is updated in memory too: the migration saves it again later.

    A database error is logged and ignored: the migration does not need it.
    """
    if workspace.portal_id == portal_id:
        return
    fields = ("portal_id", "organization", "members", "is_source_locked")
    try:
        with transaction.atomic():
            canonical = canonical_portal_workspace(portal_id, workspace.source_id)
            if canonical is None:
                # Not a stored row: nothing to link.
                return
            canonical.portal_id = portal_id
            canonical.save(update_fields=(*fields, "updated_at"))
    except DatabaseError:
        logger.warning(
            "Could not store portal id %s on workspace %s",
            portal_id,
            workspace.source_id,
            exc_info=True,
        )
        return
    for field in fields:
        setattr(workspace, field, getattr(canonical, field))
