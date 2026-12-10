"""Abstract source backend interface, source data types, and source manager."""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.module_loading import import_string

from core.models import Organization, Workspace

logger = logging.getLogger(__name__)


class SourceTokenExpired(Exception):
    """The user's token for the source can no longer be used or refreshed:
    they must log in again."""


@dataclass
class SourceFile:
    """A file available for download from a source backend."""

    id: str
    name: str  # Cleaned display name (no extension)
    extension: str  # With leading dot, e.g. ".pdf", or ""
    download_url: str  # Opaque URL or path — passed back to backend.download_file()
    raw_data: dict = field(default_factory=dict)

    @property
    def name_with_extension(self) -> str:
        return self.name + self.extension


@dataclass
class SourceFolder:
    """A folder node in a workspace's document tree."""

    name: str
    children: list["SourceFolder"] = field(default_factory=list)
    files: list[SourceFile] = field(default_factory=list)


@dataclass
class SourceOrganization:
    """An organization the user administers on the source platform."""

    id: str
    name: str


@dataclass
class SourceWorkspace:
    """A workspace available for migration from a source backend."""

    id: str
    title: str
    raw_data: dict = field(default_factory=dict)
    # Set when the source names the organization. Personal spaces leave it empty.
    organization_id: str | None = None
    organization_name: str = ""
    # Portal numeric id when the source has a second namespace (Resana slug).
    portal_id: str | None = None


def truncate_folder_files(folder: SourceFolder, limit: int) -> bool:
    """
    Keep only the first `limit` files in the tree, in pre-order (a folder's own
    files first, then its children in list order). Mutates `folder` in place.

    Returns True if any file was removed, i.e. the tree had more than `limit`
    files.
    """
    remaining = limit
    truncated = False

    def visit(node: SourceFolder) -> None:
        nonlocal remaining, truncated
        if len(node.files) > remaining:
            truncated = True
        node.files = node.files[:remaining]
        remaining -= len(node.files)
        for child in node.children:
            visit(child)

    visit(folder)
    return truncated


class AbstractSourceBackend(ABC):
    """
    Contract for any platform that can serve as a migration source.

    Implementations must be stateless and instantiable without arguments,
    as they are loaded via import_string(settings.SOURCE_BACKEND)().

    Each subclass must define `source_type` as a class attribute (e.g. "osmose",
    "filesystem"). This value is persisted in Workspace.source_type — it must never
    change once workspaces have been created from this backend.
    """

    source_type: str  # e.g. "osmose", "filesystem", "resana" — persisted in Workspace.source_type
    label: str  # Human-readable label, e.g. "Osmose" — used in migration mail content
    # True when the organization ids this backend returns belong to a second
    # namespace (Resana portal numeric ids, not GED uuids). A new Organization
    # then also stores the id as portal_id, so both namespaces find one row.
    portal_organization_ids: bool = False
    # True when get_administered_organizations() reads the source. Only then
    # may a sync drop admin links the source no longer reports; otherwise the
    # links set by hand in the Django admin are the only truth.
    lists_administered_organizations: bool = False

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # Skip check for abstract intermediate classes
        if getattr(cls, "__abstractmethods__", None):
            return

        if missing := [
            attr for attr in ("source_type", "label") if not hasattr(cls, attr)
        ]:
            raise TypeError(
                f"{cls.__name__} must define class attribute(s): {', '.join(missing)}"
            )

    @abstractmethod
    def get_workspaces(self, user) -> list[SourceWorkspace]:
        """
        Return the list of workspaces accessible to the user on this source platform.
        Used by the synchronize endpoint to populate the DB.
        """

    @abstractmethod
    def get_workspace_structure(self, workspace) -> SourceFolder:
        """
        Return the full folder/file tree for a workspace.
        The root SourceFolder is virtual — its children are the top-level folders.
        """

    @abstractmethod
    def download_file(self, file: SourceFile, destination_path: str) -> None:
        """
        Download `file` to `destination_path` on the local filesystem.
        Must handle retries and transient errors internally.
        """

    def prepare_export(self, workspace, local_folder_path: str) -> None:  # noqa: B027
        """
        Optional hook called after the local folder is assembled and before
        destinations are invoked.

        Implementations should populate workspace.members with the list of workspace
        members fetched from the source platform, then call workspace.save().
        Each entry must be a dict with keys: name, firstName, email.

        Destination backends consume workspace.members to share/invite users or
        generate platform-specific member files (e.g. osmose_users.csv for Resana,
        users_list_by_migrator.csv for archive).

        Default implementation is a no-op.
        """

    def begin_export(self, workspace) -> None:  # noqa: B027
        """
        Optional hook called before get_workspace_structure(), i.e. before any
        file is read or downloaded from the source.

        Implementations may use this to freeze the source workspace against
        concurrent edits and/or grant the migration account access it would
        otherwise lack, so the migration doesn't silently miss files (#215).

        Default implementation is a no-op.
        """

    def finalize_export(self, workspace) -> None:  # noqa: B027
        """
        Optional hook always called after begin_export(), in a `finally` block,
        even if get_workspace_structure(), the download, or a destination raises.

        Implementations should reverse what begin_export() must not leave in
        place (typically unfreeze the workspace) and must not raise: an
        exception here would replace/mask the migration's own exception, since
        this hook runs inside a `finally`. Swallow and log errors instead.

        Default implementation is a no-op.
        """

    def get_administered_organizations(self, _user) -> list[SourceOrganization]:
        """Organizations this user administers on the source platform.

        Only read when `lists_administered_organizations` is True. The default
        returns nothing: admins are then set by hand in the Django admin.
        """

        return []

    def get_organization_workspaces(
        self, _user, _organization_id: str
    ) -> list[SourceWorkspace]:
        """Shared workspaces of one organization on the source platform.

        Must include the spaces the user is not a member of: the admin list is
        the whole organization, unlike get_workspaces(). Each entry carries the
        organization id. Raise requests errors as they come: the Celery task
        fails, nothing is stored and the organization lock is dropped.
        """

        return []

    def find_workspace(self, source_ws: SourceWorkspace) -> Workspace | None:
        """The stored row for `source_ws` in synchronize(), or None to create one.

        A backend whose org sync stores rows under another id reconciles
        them here, so both syncs keep one row per source workspace.
        """
        return Workspace.objects.filter(source_id=source_ws.id).first()

    def upsert_organization_workspace(
        self, organization, source_ws: SourceWorkspace
    ) -> Workspace | None:
        """Create or update one workspace row for an organization sync.

        Returns None to skip an entry the source sent without an id. Runs in
        the transaction of sync_organization_workspaces(). The default keys
        rows by source_id, like synchronize(); a backend whose org listing
        uses another id overrides this and find_workspace() together.
        """

        if not source_ws.id:
            return None
        workspace = Workspace.objects.filter(source_id=source_ws.id).first()
        if workspace is None:
            workspace = Workspace(source_id=source_ws.id, source_type=self.source_type)
        workspace.title = source_ws.title
        workspace.organization = organization
        workspace.save()
        return workspace


def _lock_organizations(source_ws: SourceWorkspace) -> None:
    """Lock the organizations synchronize() may write for `source_ws`.

    The org refresh locks its organization row, then the advisory lock of
    each space (canonical_portal_workspace). find_workspace() takes that
    space lock too, so the organizations are locked first here: both syncs
    take the locks in the same order and one waits instead of deadlocking.
    """
    if not source_ws.organization_id:
        return
    rows = Q(source_id=source_ws.id)
    if source_ws.portal_id:
        rows |= Q(portal_id=source_ws.portal_id)
    linked = Workspace.objects.filter(rows, organization__isnull=False).values(
        "organization_id"
    )
    list(
        Organization.objects.select_for_update()
        .filter(Q(pk__in=linked) | Q(source_id=source_ws.organization_id))
        .order_by("pk")
    )


class SourceManager:
    """Load the source backend configured in settings.SOURCE_BACKEND.

    synchronize() stores the workspaces the user can migrate.
    sync_administered_organizations() stores the organizations they administer.
    The animator synchronize endpoint calls synchronize() only.
    The admin organizations route calls sync_administered_organizations().
    """

    def get_backend(self) -> AbstractSourceBackend:
        backend_class = import_string(settings.SOURCE_BACKEND)
        return backend_class()

    def synchronize(self, user) -> None:
        """Store the workspaces `user` can migrate and link them to the user.

        Called by the animator synchronize endpoint. The row comes from
        backend.find_workspace(), so a row an organization sync stored first
        (under another id) is reused instead of duplicated; source_id is then
        set to the id this sync knows.

        The organization link and portal_id are only written when the source
        sent them: an absent value keeps what an org sync stored.
        """
        backend = self.get_backend()
        source_workspaces = backend.get_workspaces(user)
        source_type = backend.source_type

        for source_ws in source_workspaces:
            # One transaction per workspace: find_workspace() may merge a
            # placeholder into the row saved below.
            with transaction.atomic():
                _lock_organizations(source_ws)
                workspace = backend.find_workspace(source_ws)
                if not workspace:
                    workspace = Workspace(
                        source_id=source_ws.id, source_type=source_type
                    )
                # Adopts a placeholder the org sync stored under the portal id.
                workspace.source_id = source_ws.id
                workspace.title = source_ws.title
                # Absent means the payload did not name an organization. Leave a
                # previous link in place: the GED list often omits the field.
                # A link set by the org sync (portal namespace) and the GED id
                # of the same space are the two ids of one organization: they
                # are reconciled into one row instead of creating a second.
                portal_linked = (
                    workspace.organization is not None
                    and workspace.organization.portal_id
                )
                if source_ws.organization_id and portal_linked:
                    workspace.organization = Organization.reconcile(
                        workspace.organization, source_ws.organization_id
                    )
                elif source_ws.organization_id:
                    workspace.organization = Organization.from_external_id(
                        source_ws.organization_id,
                        source_ws.organization_name,
                        from_portal=False,
                    )
                if source_ws.portal_id:
                    workspace.portal_id = source_ws.portal_id
                workspace.save()
                user.workspaces.add(workspace)
        # Note: workspaces that disappear from the source are NOT deleted from the DB.
        # This is intentional — this tool is designed for one-shot migrations, not
        # continuous sync. Orphaned workspace records are harmless and preserve history.

    def sync_administered_organizations(self, user) -> None:
        """Upsert administered organizations and drop stale admin links for `user`.

        When the backend lists organizations, the source is the truth: a link
        the source no longer reports is removed, including one added by hand
        in the Django admin. When it does not, nothing is touched, so hand-set
        links are the only membership.

        The source is read before the transaction opens: a source error
        leaves every stored link in place.
        """
        backend = self.get_backend()
        if not backend.lists_administered_organizations:
            logger.info(
                "Source %s does not list organizations; admin links left as is",
                backend.source_type,
            )
            return
        entries = backend.get_administered_organizations(user)
        kept = []
        with transaction.atomic():
            for entry in entries:
                organization = Organization.from_external_id(
                    entry.id,
                    entry.name,
                    from_portal=backend.portal_organization_ids,
                )
                organization.admins.add(user)
                kept.append(organization.pk)
            stale = list(user.administered_organizations.exclude(pk__in=kept))
            for organization in stale:
                organization.admins.remove(user)
        logger.info(
            "Synced %s administered organizations for user %s",
            len(kept),
            user.pk,
        )

    def sync_organization_workspaces(self, user, organization_id: str) -> None:
        """Upsert shared workspaces of one organization and stamp last_sync.

        Called from the sync_organization_workspaces Celery task. The source is
        read first, outside the transaction, so a source error stores nothing.
        The writes then run in one transaction holding a row lock on the
        organization: two admins refreshing the same organization run one
        after the other instead of both creating the same rows.

        Workspaces the source no longer lists are left as they are, like in
        synchronize(). `user` is added to the organization admins: the view
        has already checked they administer it.
        """
        backend = self.get_backend()
        # The source knows the organization by its portal id when one is
        # stored; source_id may be a GED uuid or an id set by hand.
        # A sync queued before a merge still names the row by its portal id.
        stored = Organization.find_by_external_id(organization_id)
        source_organization_id = (stored and stored.portal_id) or organization_id
        entries = backend.get_organization_workspaces(user, source_organization_id)
        now = timezone.now()
        synced = 0
        with transaction.atomic():
            # The lock serializes two refreshes of one organization, so they
            # do not both create the same placeholder rows.
            # Looked up again: a merge may have deleted `stored` since.
            organization = Organization.find_by_external_id(organization_id)
            if organization is not None:
                organization = (
                    Organization.objects.select_for_update()
                    .filter(pk=organization.pk)
                    .first()
                )
            if organization is None:
                # Only a new row takes organization_id as its portal id. A
                # stored row keeps its own: it may come from the GED namespace.
                organization = Organization.from_external_id(
                    organization_id,
                    "",
                    from_portal=backend.portal_organization_ids,
                )
            organization.admins.add(user)
            for source_ws in entries:
                if (
                    backend.upsert_organization_workspace(organization, source_ws)
                    is not None
                ):
                    synced += 1
            organization.last_sync = now
            organization.save()
        logger.info(
            "Synced %s workspaces of organization %s for user %s",
            synced,
            organization_id,
            user.pk,
        )
