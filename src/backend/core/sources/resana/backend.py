"""ResanaSourceBackend — reads workspaces from the Interstis GED API."""
# pylint: disable=too-many-lines

import html
import logging
import os

from django.conf import settings
from django.db import DatabaseError

import requests
from cryptography.fernet import InvalidToken

from core.backends.source import (
    AbstractSourceBackend,
    SourceFile,
    SourceFolder,
    SourceOrganization,
    SourceWorkspace,
)
from core.models import Workspace
from core.sources.resana.interstis_client import InterstisClient
from core.sources.resana.portal_workspaces import (
    PORTAL_SOURCE_PREFIX,
    canonical_portal_workspace,
    fetch_members,
    portal_entry_title,
    remember_portal_id,
    unlinked_ged_uuids,
)
from core.sources.resana.resana_lock_client import (
    ResanaChildDroitError,
    ResanaLockClient,
    ResanaLockError,
    ResanaParentDroitError,
)
from core.sources.resana.resana_members_client import (
    ANIMATEUR_LABEL,
    GESTIONNAIRE_CODE,
    ROLE_LABELS,
    ResanaMembersClient,
)
from core.sources.resana.token_manager import ResanaTokenExpired, ResanaTokenManager

logger = logging.getLogger(__name__)


def _folder_depth(folder: dict, by_id: dict) -> int:
    depth = 0
    seen = set()
    parent_id = folder.get("dossier_mere")
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        depth += 1
        parent = by_id.get(parent_id)
        if parent is None:
            break
        parent_id = parent.get("dossier_mere")
    return depth


def _folder_has_droit(folder: dict) -> bool:
    return _droit_ids(folder) is not None


def _droit_ids(folder: dict) -> list[str] | None:
    """User or group ids on a folder droit, or None when it has neither."""
    droit = folder.get("droit")
    if not isinstance(droit, dict):
        return None
    if (droit.get("type") or "") not in ("groupe", "utilisateur"):
        return None
    tab = droit.get("tabId")
    if tab is None:
        tab = droit.get("selected") or []
    if not isinstance(tab, list):
        tab = [tab]
    return [str(item) for item in tab]


def _limited_to_someone_else(folder: dict, owners, user_id: str) -> bool:
    """True when live owners or the folder payload droit are not exactly us."""
    ours = [str(user_id)]
    if owners is not None and [str(item) for item in owners] != ours:
        return True
    tab = _droit_ids(folder)
    return tab is not None and tab != ours


def _php_folder_name_path(folder: dict, by_id: dict) -> tuple[str, ...]:
    """Ancestor names of a PHP folder, root first, matching GED SourceFolder names."""
    parts = []
    current = folder
    seen = set()
    while current is not None:
        parts.append(html.unescape(current.get("name") or ""))
        parent_id = current.get("dossier_mere")
        if not parent_id or parent_id in seen:
            break
        seen.add(parent_id)
        current = by_id.get(parent_id)
    parts.reverse()
    return tuple(part for part in parts if part)


def _ged_folder_at(
    root: SourceFolder, path: tuple[str, ...]
) -> tuple[SourceFolder | None, tuple[str, ...] | None]:
    """Return the unique GED folder at `path`.

    The second value is the path prefix that matched more than one child.
    Both are None when a segment is missing.
    """
    node = root
    walked = []
    for name in path:
        matches = [child for child in node.children if child.name == name]
        walked.append(name)
        if len(matches) > 1:
            return None, tuple(walked)
        if not matches:
            return None, None
        node = matches[0]
    return node, None


def _php_file_name_parts(item: dict) -> tuple[str, str] | None:
    """Return (name, extension) for a PHP-listed file, or None if unnamed."""
    name = html.unescape(item.get("name") or "").strip()
    extension = str(item.get("extension") or "")
    if extension and not extension.startswith("."):
        extension = "." + extension
    if not extension:
        name, extension = os.path.splitext(name)
    if not name:
        return None
    return name, extension


def _is_descendant(folder: dict, ancestor_id: str, by_id: dict) -> bool:
    parent_id = folder.get("dossier_mere")
    seen = set()
    while parent_id and parent_id not in seen:
        if parent_id == ancestor_id:
            return True
        seen.add(parent_id)
        parent = by_id.get(parent_id)
        if parent is None:
            return False
        parent_id = parent.get("dossier_mere")
    return False


def _descendants_with_droit(root_id: str, folders: list[dict]) -> list[dict]:
    """Descendants of `root_id` that have their own droit, shallowest first."""
    by_id = {folder["id"]: folder for folder in folders}
    descendants = [
        folder
        for folder in folders
        if folder["id"] != root_id
        and _folder_has_droit(folder)
        and _is_descendant(folder, root_id, by_id)
    ]
    descendants.sort(key=lambda folder: _folder_depth(folder, by_id))
    return descendants


# finalize_export() runs in a `finally` in the export task: it must never raise, or it
# would replace the migration's own exception. These are the exceptions its PHP-portal
# calls can realistically raise; anything else is a genuine bug and should surface.
_FINALIZE_EXPORT_EXCEPTIONS = (
    requests.RequestException,
    ResanaLockError,
    ResanaTokenExpired,
    InvalidToken,
    ValueError,
    KeyError,
)


def _portal_workspace_maps_from_listings(
    *listings,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return slug→uuid and uuid→slug from portal workspace lists.

    Interstis D6 does not return GED uuids. listerMesEspaces does, but only
    for spaces the user is a member of (including locked ones).
    """
    uuid_by_slug = {}
    for listing in listings:
        if not isinstance(listing, list):
            continue
        for item in listing:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug")
            uuid = item.get("uuid")
            if slug and uuid:
                uuid_by_slug[str(slug)] = str(uuid)
    slug_by_uuid = {uuid: slug for slug, uuid in uuid_by_slug.items()}
    return uuid_by_slug, slug_by_uuid


def _portal_workspace_maps(members_client) -> tuple[dict[str, str], dict[str, str]]:
    """Slug→uuid and uuid→slug for the spaces the signed-in user belongs to.

    A failed listing is logged and skipped, never raised: the maps only
    decide whether a row gets its GED uuid now or a `portal:` placeholder
    that the next animator sync adopts. Losing them must not fail the sync.
    """
    listings = []
    for getter in (
        members_client.get_workspaces,
        members_client.get_locked_workspaces,
    ):
        try:
            listings.append(getter())
        except (
            requests.RequestException,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
        ):
            logger.warning(
                "Could not list portal workspaces for uuid mapping",
                exc_info=True,
            )
    return _portal_workspace_maps_from_listings(*listings)


def _portal_is_locked(raw: dict) -> bool:
    """True when gererPerimetresInformations reports figer=1."""
    return raw.get("figer") in (1, "1", True)


def _portal_is_deleted(entry: dict) -> bool:
    """True when gererPerimetresInformations reports the space as deleted.

    D6 still lists deleted spaces (supprime=1 or perimeter_is_deleted). A
    space only pending deletion (demandeSuppression) still exists and is
    kept: its data can still be migrated.
    """
    return entry.get("supprime") in (1, "1", True) or entry.get(
        "perimeter_is_deleted"
    ) in (1, "1", True)


_ORGANIZATION_ENTRY_TYPE = "licence"


def _is_organization_entry(entry: dict) -> bool:
    """True when a getPerimetre entry is an organization (type "licence").

    getPerimetre(admin=true, licence=true) is filtered by the portal: a real
    answer (preprod, 2026-12-07) only lists the licences the session
    administers, as {id, name, type, logo}, with no role field. Spaces
    ("espace") are not organizations and are skipped.
    """
    return str(entry.get("type") or "").strip().casefold() == _ORGANIZATION_ENTRY_TYPE


class ResanaSourceBackend(AbstractSourceBackend):
    source_type = "resana"
    label = "Resana"
    portal_organization_ids = True
    lists_administered_organizations = True

    def __init__(self):
        self._user = None

    def _get_client(self) -> InterstisClient:
        """Return an authenticated InterstisClient for the current user context.

        Raises RuntimeError if no user has been set yet (programming error).
        """
        if self._user is None:
            raise RuntimeError(
                "No user context set on ResanaSourceBackend. "
                "Call get_workspaces() or get_workspace_structure() first."
            )
        token = ResanaTokenManager(self._user).get_valid_token()
        return InterstisClient(token)

    def _get_members_client(
        self, access_token: str | None = None
    ) -> ResanaMembersClient:
        manager = ResanaTokenManager(self._user)
        return ResanaMembersClient(
            access_token=(
                manager.get_valid_token() if access_token is None else access_token
            ),
            session_id=manager.get_session_id(),
            csrf_token=manager.get_csrf_token(),
            base_url=settings.RESANA_WEB_ENDPOINT,
        )

    def _get_lock_client(self, access_token: str | None = None) -> ResanaLockClient:
        manager = ResanaTokenManager(self._user)
        return ResanaLockClient(
            access_token=(
                manager.get_valid_token() if access_token is None else access_token
            ),
            session_id=manager.get_session_id(),
            csrf_token=manager.get_csrf_token(),
            base_url=settings.RESANA_WEB_ENDPOINT,
        )

    def get_workspaces(self, user) -> list[SourceWorkspace]:
        """Return workspaces where `user` can migrate: shared workspaces where the
        user holds the GESTIONNAIRE (Animateur) role, and personal workspaces
        only when RESANA_MIGRATE_PERSONAL_WORKSPACES is enabled (issue #163).

        Resana's GED API lists every workspace the user belongs to regardless of
        role, so Lecteur/Contributeur-only workspaces are filtered out here using
        the PHP portal's role data (not exposed by the GED API).
        """
        self._user = user
        client = self._get_client()
        members_client = self._get_members_client()
        # The role listing has no GED uuid: join it through the PHP slug, since
        # matching on the name would also list a homonym the user doesn't manage.
        manager_slugs = {
            ws["slug"]
            for ws in members_client.get_workspaces_with_role()
            if ws["role_code"] == GESTIONNAIRE_CODE
        }
        portal_listing = members_client.get_workspaces()
        manager_uuids = {
            ws["uuid"] for ws in portal_listing if ws["slug"] in manager_slugs
        }
        raw_workspaces = client.get_workspaces()
        unresolved_uuids = {
            ws["uuid"]
            for ws in raw_workspaces
            if not ws.get("isPersonalWorkspace") and ws["uuid"] not in manager_uuids
        }
        # getOngletTrie omits locked spaces: their portal id comes from here.
        slug_by_uuid = self._get_managed_locked_workspace_slugs(
            members_client, unresolved_uuids
        )
        manager_uuids |= slug_by_uuid.keys()
        slug_by_uuid.update(_portal_workspace_maps_from_listings(portal_listing)[1])
        workspaces = []
        for ws in raw_workspaces:
            name = html.unescape(ws["name"])
            if ws.get("isPersonalWorkspace"):
                if not settings.RESANA_MIGRATE_PERSONAL_WORKSPACES:
                    continue
            elif ws["uuid"] not in manager_uuids:
                continue
            organization_id, organization_name = _shared_organization(ws)
            workspaces.append(
                SourceWorkspace(
                    id=ws["uuid"],
                    title=name,
                    raw_data=ws,
                    organization_id=organization_id,
                    organization_name=organization_name,
                    portal_id=slug_by_uuid.get(ws["uuid"]),
                )
            )
        return workspaces

    def get_administered_organizations(self, user) -> list[SourceOrganization]:
        """Organizations `user` administers, read from portal getPerimetre.

        The portal already restricts the answer to the licences the user
        administers, so every entry of type "licence" is kept. The entries
        carry no role field: whether an Ambassadeur also gets them back is
        still to be confirmed with Interstis.

        The ids are portal numeric ids, hence `portal_organization_ids`.
        """
        self._user = user
        ResanaTokenManager(user).ensure_offline_token()
        entries = self._get_members_client().get_administered_organizations()
        logger.info(
            "getPerimetre returned %s entries for user %s: %s",
            len(entries),
            user.pk,
            [
                {
                    "id": entry.get("id"),
                    "type": entry.get("type"),
                    "keys": sorted(entry),
                }
                for entry in entries
                if isinstance(entry, dict)
            ],
        )
        organizations = []
        for entry in entries:
            if not _is_organization_entry(entry):
                continue
            source_id = _portal_entry_id(entry)
            if source_id is None:
                continue
            organizations.append(
                SourceOrganization(
                    id=source_id,
                    name=_portal_organization_name(entry, ""),
                )
            )
        return organizations

    def get_organization_workspaces(
        self, user, organization_id: str
    ) -> list[SourceWorkspace]:
        """Every shared space of the organization, from the portal (Interstis D6).

        D6 returns spaces the admin is not a member of, but only their portal
        id, not the GED uuid that synchronize() and the migration use. The
        uuid is looked up in the user's own portal listings; a space missing
        there gets the id `portal:<portal id>`, a placeholder the animator
        sync adopts later (see portal_workspaces).

        Member lists are fetched one after the other. A failed member call leaves
        `members` out of raw_data so the stored list is kept; an empty list
        is a real answer and replaces it.
        """
        self._user = user
        ResanaTokenManager(user).ensure_offline_token()
        members_client = self._get_members_client()
        entries = members_client.get_organization_workspaces(organization_id)
        uuid_by_slug, _ = _portal_workspace_maps(members_client)
        entries = [
            (portal_id, entry)
            for entry in entries
            if not _portal_is_deleted(entry)
            and (portal_id := _portal_entry_id(entry)) is not None
        ]
        members_by_id = fetch_members(
            members_client, [portal_id for portal_id, _ in entries]
        )
        uuid_by_slug |= unlinked_ged_uuids(entries, uuid_by_slug, members_by_id)
        workspaces = []
        for portal_id, entry in entries:
            title = portal_entry_title(entry, portal_id)
            ged_uuid = uuid_by_slug.get(portal_id)
            raw = {
                "portal_id": portal_id,
                "uuid": ged_uuid,
                "figer": entry.get("figer"),
            }
            if members_by_id.get(portal_id) is not None:
                raw["members"] = members_by_id[portal_id]
            workspaces.append(
                SourceWorkspace(
                    id=ged_uuid or f"{PORTAL_SOURCE_PREFIX}{portal_id}",
                    title=title,
                    organization_id=organization_id,
                    portal_id=portal_id,
                    raw_data=raw,
                )
            )
        return workspaces

    def find_workspace(self, source_ws: SourceWorkspace) -> Workspace | None:
        """Reuse the row an org sync stored for this space, placeholder included."""
        if not source_ws.portal_id:
            return super().find_workspace(source_ws)
        return canonical_portal_workspace(source_ws.portal_id, source_ws.id)

    def upsert_organization_workspace(
        self, organization, source_ws: SourceWorkspace
    ) -> Workspace | None:
        """Store one portal space on its single row, keyed by portal_id.

        canonical_portal_workspace() picks the row (GED row, placeholder, or
        none) and merges duplicates, so this must run in a transaction, which
        sync_organization_workspaces() provides. The GED uuid replaces a
        placeholder source_id as soon as it is known, never the reverse.
        is_source_locked mirrors the portal figer flag on every refresh.
        """
        portal_id = source_ws.portal_id or source_ws.raw_data.get("portal_id")
        if not portal_id and source_ws.id.startswith(PORTAL_SOURCE_PREFIX):
            portal_id = source_ws.id.removeprefix(PORTAL_SOURCE_PREFIX)
        if not portal_id:
            logger.warning("Skipping a portal workspace with no id")
            return None
        ged_uuid = source_ws.raw_data.get("uuid")
        placeholder = f"{PORTAL_SOURCE_PREFIX}{portal_id}"
        workspace = canonical_portal_workspace(portal_id, ged_uuid)
        if workspace is None:
            workspace = Workspace(
                portal_id=portal_id,
                source_id=ged_uuid or placeholder,
                source_type=self.source_type,
                title=source_ws.title,
                organization=organization,
            )
        workspace.portal_id = portal_id
        workspace.title = source_ws.title
        workspace.organization = organization
        if not workspace.source_type:
            workspace.source_type = self.source_type
        if ged_uuid:
            workspace.source_id = ged_uuid
        elif not workspace.source_id:
            workspace.source_id = placeholder
        workspace.is_source_locked = _portal_is_locked(source_ws.raw_data)
        # Absent means the member call failed. Keep the stored list.
        # A returned list, including an empty one, is the new value.
        if "members" in source_ws.raw_data and isinstance(
            source_ws.raw_data["members"], list
        ):
            workspace.members = source_ws.raw_data["members"]
        workspace.save()
        return workspace

    @staticmethod
    def _get_managed_locked_workspace_slugs(
        members_client, candidate_uuids: set[str]
    ) -> dict[str, str]:
        """Return slug by uuid of the locked `candidate_uuids` the user animates.

        Locked workspaces are missing from listerMesEspacesV2, so the role is read
        from each workspace page instead. Any doubt excludes the workspace.
        """
        if not candidate_uuids:
            return {}
        try:
            locked_workspaces = members_client.get_locked_workspaces()
        # The listing is parsed without validation: an unexpected payload shape
        # surfaces as KeyError/TypeError/AttributeError, and must not fail the sync.
        except (
            requests.RequestException,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ):
            logger.warning(
                "Could not list locked Resana workspaces, skipping them",
                exc_info=True,
            )
            return {}
        slugs = {}
        for ws in locked_workspaces:
            if ws["uuid"] not in candidate_uuids:
                continue
            try:
                role_label = members_client.get_own_role_label(ws["slug"])
            except requests.RequestException:
                logger.warning(
                    "Could not read role on locked Resana workspace %s, skipping it",
                    ws["slug"],
                    exc_info=True,
                )
                continue
            if role_label is None:
                logger.warning(
                    "No role badge on locked Resana workspace %s, skipping it",
                    ws["slug"],
                )
            elif role_label == ANIMATEUR_LABEL:
                slugs[ws["uuid"]] = str(ws["slug"])
            elif role_label not in ROLE_LABELS:
                logger.warning(
                    "Unexpected role %r on locked Resana workspace %s, skipping it",
                    role_label,
                    ws["slug"],
                )
        return slugs

    def get_workspace_structure(self, run) -> SourceFolder:
        self._user = run.user
        client = self._get_client()
        workspace = run.workspace
        root = self._explore_folder(workspace.source_id, "", client)
        slug = (workspace.source_lock_state or {}).get("slug")
        if slug:
            self._add_php_listed_files(workspace, root, slug)
        return root

    def download_file(self, file: SourceFile, destination_path: str) -> None:
        if file.raw_data.get("php"):
            self._get_lock_client().download_file(
                file.raw_data["slug"], file.id, destination_path
            )
            return
        client = self._get_client()
        client.download_file(file.download_url, destination_path)

    def prepare_export(self, run, local_folder_path: str) -> None:
        workspace = run.workspace
        self._user = run.user
        client = self._get_members_client()
        slug = client.find_slug_by_workspace_uuid(workspace.source_id)
        if slug is None:
            logger.warning(
                "No Resana slug found for workspace %s (GED uuid %s), skipping members",
                workspace.id,
                workspace.source_id,
            )
            return
        workspace.members = client.list_workspace_members(slug)
        workspace.save()

    def begin_export(self, run) -> None:
        """Freeze the workspace and grant our migration account access to every folder.

        Runs before any file is read, so a concurrent edit can't be missed and a
        folder we otherwise lack rights on doesn't get silently skipped (#215).
        For each root, saveDroit first; recover from a child-droit or already-
        limited error by unlocking the blocker, then retry. File-level droits
        are left as-is: restricted files are listed and downloaded via the
        PHP portal later. The portal default inbox (defaut == "1") cannot be
        limited and is left as-is. Folder grants stay in place after the run;
        finalize_export() only unfreezes the workspace.

        Idempotent: if the workspace is already locked, or a folder is already
        restricted to exactly our account, we don't touch it again.
        """
        workspace = run.workspace
        self._user = run.user
        # A task that waited in the queue past the offline token idle timeout
        # must fail here, not hours later with the workspace left locked.
        ResanaTokenManager(self._user).ensure_offline_token()
        members_client = self._get_members_client()
        slug = members_client.find_slug_by_workspace_uuid(workspace.source_id)
        if slug is None:
            logger.warning(
                "No Resana slug found for workspace %s (GED uuid %s), "
                "migrating without locking it",
                workspace.id,
                workspace.source_id,
            )
            return
        remember_portal_id(workspace, slug)

        lock_client = self._get_lock_client()
        previous_state = workspace.source_lock_state or {}

        already_locked = members_client.is_workspace_locked(slug)

        # Merge with a previous run's state: if it was killed before
        # finalize_export(), the workspace lock is still ours to reverse.
        # The lock is recorded before its remote call, so a crash in between
        # can't leave a lock we don't know to reverse. A folder grant is
        # recorded only after saveDroit returns; a retry checks the live
        # owners and grants again when they are not us.
        granted_folder_ids = list(previous_state.get("folders_granted_by_us", []))
        workspace.source_lock_state = {
            **previous_state,
            "slug": slug,
            "workspace_locked_by_us": (
                previous_state.get("workspace_locked_by_us", False)
                or not already_locked
            ),
            "folders_granted_by_us": granted_folder_ids,
        }
        workspace.save(update_fields=["source_lock_state"])

        if not already_locked:
            lock_client.lock_workspace(slug)
            if not members_client.is_workspace_locked(slug):
                raise ResanaLockError(f"Workspace {slug} is still unlocked after figer")

        user_id = lock_client.get_connected_user_id()
        folders = lock_client.list_folders(slug)
        # Locking or unlocking a droit does not change which folders getFolders
        # returns, so the structure step can reuse this listing.
        workspace.source_lock_state["php_folders"] = folders
        workspace.save(update_fields=["source_lock_state"])
        for folder in folders:
            if folder.get("dossier_mere") is not None:
                continue
            if str(folder.get("defaut") or "") == "1":
                continue
            current_owners = lock_client.get_folder_access_owners(slug, folder["id"])
            if current_owners == [user_id]:
                continue
            self._grant_root_folder(
                workspace, lock_client, user_id, folder, folders, current_owners
            )

    def finalize_export(self, run) -> None:
        """Unlock the workspace if we locked it ourselves (#215). Folder
        saveDroit restrictions stay in place.

        Always runs, even if the migration failed. Never raises: every call is
        best-effort and logged individually so one failure doesn't prevent the
        rest of the cleanup, and so it can't mask the migration's own exception
        (this runs inside a `finally`).
        """
        workspace = run.workspace
        lock_state = dict(workspace.source_lock_state or {})
        slug = lock_state.get("slug")
        if slug is None:
            return

        self._user = run.user
        try:
            # Fetched once: in the last minute of the access token, a second
            # Keycloak timeout would outlast it.
            token = ResanaTokenManager(self._user).get_token_for_cleanup()
            lock_client = self._get_lock_client(access_token=token)
            members_client = self._get_members_client(access_token=token)
        except _FINALIZE_EXPORT_EXCEPTIONS:
            logger.error(
                "Could not build clients to finalize export for workspace %s, "
                "Resana lock state left to reverse by hand: %s",
                workspace.id,
                lock_state,
                exc_info=True,
            )
            return

        if lock_state.get("workspace_locked_by_us", False):
            try:
                self._unlock_workspace(lock_client, members_client, slug)
                lock_state["workspace_locked_by_us"] = False
            except _FINALIZE_EXPORT_EXCEPTIONS:
                logger.error(
                    "Could not unlock Resana workspace %s (workspace %s)",
                    slug,
                    workspace.id,
                    exc_info=True,
                )
        else:
            logger.info(
                "Workspace %s was not locked by us (or lock state is unknown), "
                "leaving its lock state untouched.",
                workspace.id,
            )

        lock_state.pop("php_folders", None)
        workspace.source_lock_state = lock_state
        try:
            workspace.save(update_fields=["source_lock_state"])
        except DatabaseError:
            logger.error(
                "Could not save source_lock_state for workspace %s, "
                "Resana lock state left to reverse: %s",
                workspace.id,
                lock_state,
                exc_info=True,
            )

    @staticmethod
    def _grant_root_folder(  # noqa: PLR0913  # pylint: disable=too-many-arguments
        workspace, lock_client, user_id, root, folders, owners
    ) -> None:
        """saveDroit `root` to the starter, recovering from portal lock errors.

        A root whose live owners or payload droit are not exactly our user is
        unlocked first. Child droits: unlock descendants (shallowest first),
        then retry. Unlocking a child blocked by a locked parent unlocks that
        parent first. Any other saveDroit failure is raised without unlocking,
        so we never migrate a subset and never clear a droit we did not see.
        """
        slug = workspace.source_lock_state["slug"]
        by_id = {folder["id"]: folder for folder in folders}

        def grant() -> None:
            lock_client.grant_folder_access(slug, root["id"], user_id)
            granted = workspace.source_lock_state["folders_granted_by_us"]
            if root["id"] not in granted:
                granted.append(root["id"])
                workspace.save(update_fields=["source_lock_state"])

        def drop_descendants() -> None:
            for child in _descendants_with_droit(root["id"], folders):
                ResanaSourceBackend._release_folder(
                    workspace, lock_client, slug, child, by_id
                )

        if _limited_to_someone_else(root, owners, user_id):
            ResanaSourceBackend._release_folder(
                workspace, lock_client, slug, root, by_id
            )
        try:
            grant()
        except ResanaChildDroitError:
            drop_descendants()
            grant()

    def _add_php_listed_files(self, workspace, root: SourceFolder, slug: str) -> None:
        """Append files the PHP GED lists that GED explore omitted.

        Folder saveDroit does not lift a file-level droit, so those files never
        appear in explore. The animator session can still list and download them.
        Skip the default inbox: it is not migrated. A PHP file with no droit and
        the same name as a GED file is the same file. A restricted file that
        shares a name is kept under a disambiguated name. A folder path that
        matches more than one GED folder is skipped. Both cases are recorded
        for the starter's mail. A folder path that matches no GED folder is
        logged and left unmigrated. Prefer the folder list saved by
        begin_export when it is present.
        """
        lock_client = self._get_lock_client()
        lock_state = workspace.source_lock_state or {}
        if "php_folders" in lock_state:
            folders = lock_state["php_folders"] or []
        else:
            folders = lock_client.list_folders(slug)
        by_id = {folder["id"]: folder for folder in folders}
        duplicates = []
        for folder in folders:
            if str(folder.get("defaut") or "") == "1":
                continue
            path = _php_folder_name_path(folder, by_id)
            ged_folder, ambiguous = _ged_folder_at(root, path)
            if ambiguous is not None:
                logger.warning(
                    "Resana folder path %s matches more than one GED folder, "
                    "skipping its PHP files",
                    " / ".join(ambiguous),
                )
                duplicates.extend(
                    self._unplaced_php_files(lock_client, slug, folder["id"], ambiguous)
                )
                continue
            if ged_folder is None:
                self._warn_unmatched_php_files(lock_client, slug, folder["id"], path)
                continue
            self._append_php_files(
                ged_folder, lock_client, slug, folder["id"], path, duplicates
            )
        self._store_duplicate_files(workspace, duplicates)

    @staticmethod
    def _store_duplicate_files(workspace, duplicates) -> None:
        """Save this run's duplicate list; remail when it differs from the previous one."""
        state = dict(workspace.source_lock_state or {})
        previous = {
            (item.get("name"), item.get("path"))
            for item in (state.get("duplicate_files") or [])
            if isinstance(item, dict)
        }
        current = {(item["name"], item["path"]) for item in duplicates}
        # This run's listing replaces the previous one. A different list must
        # be mailed again even if a earlier mail already went out.
        if current != previous:
            state.pop("duplicate_files_mail_sent", None)
        state["duplicate_files"] = duplicates
        workspace.source_lock_state = state
        workspace.save(update_fields=["source_lock_state"])

    def _append_php_files(  # noqa: PLR0913  # pylint: disable=too-many-arguments
        self, ged_folder, lock_client, slug, folder_id, path, duplicates
    ) -> None:
        """Add PHP files missing from `ged_folder`, keeping a restricted name clash."""
        folder_path = " / ".join(path)
        existing = {source.name_with_extension for source in ged_folder.files}
        for item in lock_client.list_files(slug, folder_id):
            parts = _php_file_name_parts(item)
            if parts is None:
                continue
            name, extension = parts
            key = name + extension
            if key in existing:
                if not item.get("droit"):
                    continue
                duplicates.append({"name": key, "path": folder_path})
                name = f"{name} ({item['id']})"
                key = name + extension
            ged_folder.files.append(
                SourceFile(
                    id=item["id"],
                    name=name,
                    extension=extension,
                    download_url=item["id"],
                    raw_data={"php": True, "slug": slug},
                )
            )
            existing.add(key)

    def _warn_unmatched_php_files(self, lock_client, slug, folder_id, path) -> None:
        """Log each named file whose PHP folder matches no GED folder."""
        folder_path = " / ".join(path)
        for item in lock_client.list_files(slug, folder_id):
            parts = _php_file_name_parts(item)
            if parts is None:
                continue
            name, extension = parts
            # As far as we understand, this case should not happen.
            logger.warning(
                "Resana file %s at %s matches no GED folder, skipping it",
                name + extension,
                folder_path,
            )

    def _unplaced_php_files(self, lock_client, slug, folder_id, path) -> list[dict]:
        """Files we could not attach because their folder path was ambiguous."""
        unplaced = []
        folder_path = " / ".join(path)
        for item in lock_client.list_files(slug, folder_id):
            parts = _php_file_name_parts(item)
            if parts is None:
                continue
            name, extension = parts
            unplaced.append({"name": name + extension, "path": folder_path})
        return unplaced

    @staticmethod
    def _release_folder(workspace, lock_client, slug, folder, by_id) -> None:
        """deverouille `folder`, unlocking a locked parent first if the portal asks."""
        seen = set()

        def release(current) -> None:
            current_id = current["id"]
            seen.add(current_id)
            try:
                lock_client.release_folder_access(slug, current_id)
            except ResanaParentDroitError as error:
                parent = by_id.get(current.get("dossier_mere"))
                if parent is None:
                    raise
                # A dossier_mere cycle would recurse forever. The other parent
                # walks already stop; this one must too.
                if parent["id"] in seen:
                    raise ResanaLockError(
                        f"Folder {current_id} repeats {parent['id']} in dossier_mere"
                    ) from error
                release(parent)
                lock_client.release_folder_access(slug, current_id)
            ResanaSourceBackend._record_permission_removed(workspace, current)

        release(folder)

    @staticmethod
    def _record_permission_removed(workspace, folder) -> None:
        removed = list(workspace.source_lock_state.get("permissions_removed") or [])
        if folder["id"] not in {item["id"] for item in removed}:
            removed.append({"id": folder["id"], "name": folder.get("name", "")})
            workspace.source_lock_state["permissions_removed"] = removed
            workspace.save(update_fields=["source_lock_state"])

    @staticmethod
    def _unlock_workspace(lock_client, members_client, slug: str) -> None:
        """Unlock the workspace, raising ResanaLockError if it still reads as locked."""
        lock_client.unlock_workspace(slug)
        if members_client.is_workspace_locked(slug):
            raise ResanaLockError(f"Workspace {slug} is still locked after defiger")

    def _explore_folder(self, uuid: str, name: str, client) -> SourceFolder:
        """Recursively fetch a folder's contents via the Interstis explore endpoint.

        The API returns one level at a time, so each child folder requires a
        separate explore() call.
        """
        members = client.explore(uuid)
        folder = SourceFolder(name=name)
        if not members:
            return folder
        raw = members[0]
        for raw_child in raw.get("folders", []):
            folder.children.append(
                self._explore_folder(
                    raw_child["uuid"], html.unescape(raw_child.get("name", "")), client
                )
            )
        for raw_file in raw.get("files", []):
            extension = raw_file.get("extension", "")
            if extension and not extension.startswith("."):
                extension = "." + extension
            folder.files.append(
                SourceFile(
                    id=raw_file["uuid"],
                    name=html.unescape(raw_file.get("name", "")),
                    extension=extension,
                    download_url=raw_file["uuid"],
                    raw_data=raw_file,
                )
            )
        return folder


def _shared_organization(workspace: dict) -> tuple[str | None, str]:
    """Return the organization id and name carried by a GED workspace.

    Personal spaces are never attached. The field is optional and may be a
    string id or an object with id/uuid and name/nom.
    """
    if workspace.get("isPersonalWorkspace"):
        return None, ""
    raw = workspace.get("organization")
    if isinstance(raw, str) and raw:
        return raw, ""
    if isinstance(raw, dict):
        org_id = raw.get("id") or raw.get("uuid")
        if org_id:
            name = raw.get("name") or raw.get("nom") or ""
            return str(org_id), html.unescape(str(name)) if name else ""
    return None, ""


def _portal_entry_id(entry: dict) -> str | None:
    """The portal id of an entry as a string, or None (logged) when missing."""
    raw = entry.get("id")
    if raw in (None, ""):
        logger.warning("Skipping a portal entry with no id")
        return None
    return str(raw)


def _portal_organization_name(entry: dict, fallback: str) -> str:
    """The entry's name with HTML entities decoded (the portal escapes them)."""
    name = entry.get("name")
    if not name:
        return fallback
    return html.unescape(str(name))
