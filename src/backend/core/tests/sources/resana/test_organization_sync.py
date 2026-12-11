"""Portal organization calls and the tasks that store them."""

import threading
from unittest.mock import MagicMock, patch

from django.db import DatabaseError, connection, transaction

import pytest
import requests
from django_celery_results.models import TaskResult

from core.backends.source import (
    AbstractSourceBackend,
    SourceFolder,
    SourceManager,
    SourceWorkspace,
)
from core.factories import OrganizationFactory, UserFactory, WorkspaceFactory
from core.models import ExtraTaskInfo, Organization, Workspace
from core.retrying_session import _max_attempts_cap, limited_retries
from core.sources.resana.backend import ResanaSourceBackend
from core.sources.resana.portal_workspaces import canonical_portal_workspace
from core.sources.resana.resana_members_client import (
    ResanaMembersClient,
    ResanaPortalError,
)

RESANA_BACKEND = "core.sources.resana.backend.ResanaSourceBackend"

pytestmark = pytest.mark.django_db


def _client():
    with patch("core.sources.resana.resana_members_client.RetryingSession"):
        client = ResanaMembersClient(
            access_token="tok",
            session_id="sess",
            csrf_token="csrf",
            base_url="https://resana.example",
        )
    client.session = MagicMock()
    return client


def _response(payload):
    response = MagicMock()
    response.json.return_value = payload
    return response


def test_get_workspaces_reads_the_organization_and_skips_personal_ones(settings):
    """The GED organization is kept for a shared space and dropped for a personal one."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.RESANA_MIGRATE_PERSONAL_WORKSPACES = True
    raw_workspaces = [
        {
            "uuid": "ws-1",
            "name": "Espace Projet",
            "isPersonalWorkspace": False,
            "organization": {"id": "12", "name": "Mair&amp;ie"},
        },
        {
            "uuid": "ws-me",
            "name": "Mon espace",
            "isPersonalWorkspace": True,
            "organization": {"id": "12", "name": "Mairie"},
        },
    ]

    with patch(
        "core.sources.resana.backend.ResanaTokenManager"
    ) as token_manager, patch(
        "core.sources.resana.backend.InterstisClient"
    ) as ged, patch("core.sources.resana.backend.ResanaMembersClient") as members:
        token_manager.return_value.get_valid_token.return_value = "tok"
        ged.return_value.get_workspaces.return_value = raw_workspaces
        members.return_value.get_workspaces_with_role.return_value = [
            {"slug": "slug-1", "name": "Espace Projet", "role_code": "GESTIONNAIRE"}
        ]
        members.return_value.get_workspaces.return_value = [
            {"slug": "slug-1", "name": "Espace Projet", "uuid": "ws-1"}
        ]
        members.return_value.get_locked_workspaces.return_value = []
        result = ResanaSourceBackend().get_workspaces(MagicMock())

    by_id = {workspace.id: workspace for workspace in result}
    assert by_id["ws-1"].organization_id == "12"
    assert by_id["ws-1"].organization_name == "Mair&ie"
    assert by_id["ws-me"].organization_id is None


def test_administered_organizations_page_until_a_short_page():
    """offset/limit walks the list and stops on a page shorter than the limit."""
    client = _client()
    pages = {
        0: [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}],
        2: [{"id": "3", "name": "C"}],
    }

    def post(_url, data, **_kwargs):
        return _response({"tabPerimetres": pages[data["offset"]]})

    client.session.post.side_effect = post
    with patch("core.sources.resana.resana_members_client._PAGE_SIZE", 2):
        result = client.get_administered_organizations()

    assert [item["id"] for item in result] == ["1", "2", "3"]
    first = client.session.post.call_args_list[0]
    assert first.args[0].endswith("/public/perimetre/getPerimetre")
    assert first.kwargs["data"]["admin"] == "true"
    assert first.kwargs["data"]["licence"] == "true"


def test_organization_workspaces_send_the_organization_id():
    client = _client()
    client.session.post.return_value = _response(
        {"tabPerimetreFilles": [{"id": "4521", "nom": "Espace"}]}
    )
    result = client.get_organization_workspaces("12")
    assert result[0]["nom"] == "Espace"
    sent = client.session.post.call_args.kwargs["data"]
    assert sent["id_perimetre_mere"] == "12"
    assert sent["json_uniquement"] == "true"


def test_portal_error_object_is_a_failure():
    """HTTP 200 with an error object is a refusal, not an empty list."""
    client = _client()
    client.session.post.return_value = _response(
        {"error": {"message": ["Vous n'avez pas le droit"]}}
    )
    with pytest.raises(ResanaPortalError):
        client.get_administered_organizations()


def test_portal_http_error_is_raised():
    client = _client()
    response = _response({})
    response.raise_for_status.side_effect = requests.HTTPError("500")
    client.session.post.return_value = response
    with pytest.raises(requests.HTTPError):
        client.get_organization_workspaces("12")


def test_repeated_page_does_not_loop():
    """A portal that ignores offset must not be requested forever."""
    client = _client()
    client.session.post.return_value = _response(
        {"tabPerimetres": [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}]}
    )
    with patch("core.sources.resana.resana_members_client._PAGE_SIZE", 2):
        result = client.get_administered_organizations()
    assert [item["id"] for item in result] == ["1", "2"]
    assert client.session.post.call_count == 2


def test_sync_administered_organizations_upserts_and_drops_stale_links(settings):
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    user = UserFactory()
    other = UserFactory()
    kept = OrganizationFactory(source_id="12", name="Old")
    kept.admins.add(user)
    gone = OrganizationFactory(source_id="99", name="Gone")
    gone.admins.add(user, other)

    with patch(
        "core.sources.resana.backend.ResanaTokenManager"
    ) as token_manager, patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        token_manager.return_value.get_valid_token.return_value = "tok"
        token_manager.return_value.get_session_id.return_value = "sess"
        token_manager.return_value.get_csrf_token.return_value = "csrf"
        members.return_value.get_administered_organizations.return_value = [
            {
                "id": 12,
                "name": "Caf&eacute;",
                "type": "licence",
            },
            {
                "id": "13",
                "name": "New",
                "type": "licence",
            },
        ]
        SourceManager().sync_administered_organizations(user)

    kept.refresh_from_db()
    assert kept.name == "Café"
    assert kept.portal_id == "12"
    assert kept.last_sync is None
    assert set(kept.admins.all()) == {user}
    created = Organization.objects.get(source_id="13")
    assert created.portal_id == "13"
    assert created.name == "New"
    assert user in created.admins.all()
    gone.refresh_from_db()
    assert user not in gone.admins.all()
    assert other in gone.admins.all()
    token_manager.return_value.ensure_offline_token.assert_called_once()


def test_sync_administered_organizations_keeps_only_licences(settings):
    """Spaces getPerimetre may return are not organizations: only licences are kept."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    user = UserFactory()
    organization = OrganizationFactory(source_id="14")
    organization.admins.add(user)

    with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        # The shape of a real answer: {id, name, type, logo}, no role field.
        members.return_value.get_administered_organizations.return_value = [
            {"id": "12", "name": "Kept", "type": "licence", "logo": "/l.png"},
            {"id": "13", "name": "A space", "type": "espace", "logo": "/e.png"},
            {"id": "14", "name": "No type"},
        ]
        SourceManager().sync_administered_organizations(user)

    assert list(
        Organization.objects.filter(admins=user).values_list("source_id", flat=True)
    ) == ["12"]


def test_sync_administered_organizations_keeps_admins_when_the_portal_fails(settings):
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    user = UserFactory()
    organization = OrganizationFactory(source_id="12")
    organization.admins.add(user)
    with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        members.return_value.get_administered_organizations.side_effect = (
            ResanaPortalError("refused")
        )
        with pytest.raises(ResanaPortalError):
            SourceManager().sync_administered_organizations(user)
    assert user in organization.admins.all()


def test_sync_organization_workspaces_creates_the_organization_and_rows(settings):
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    user = UserFactory()
    existing = WorkspaceFactory(
        source_id="02-01-abc",
        portal_id="4521",
        source_type="resana",
        title="Old",
    )
    Workspace.objects.filter(pk=existing.pk).update(source_id="02-01-abc")
    orphan = WorkspaceFactory(source_id="02-01-keep", title="Keep")
    blank = WorkspaceFactory(source_type="resana", title="Blank")
    Workspace.objects.filter(pk=blank.pk).update(source_id="", portal_id="7")

    with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        members.return_value.get_organization_workspaces.return_value = [
            {"id": "4521", "nom": "Renamed"},
            {"id": "4522", "nom": "Fresh"},
            {"id": "7", "nom": "Filled"},
            {"nom": "no id"},
        ]
        SourceManager().sync_organization_workspaces(user, "12")

    organization = Organization.objects.get(source_id="12")
    assert organization.name == "12"
    assert organization.portal_id == "12"
    assert organization.last_sync is not None
    assert user in organization.admins.all()
    existing.refresh_from_db()
    assert existing.source_id == "02-01-abc"
    assert existing.title == "Renamed"
    assert existing.organization == organization
    fresh = Workspace.objects.get(portal_id="4522")
    assert fresh.source_id == "portal:4522"
    assert fresh.source_type == "resana"
    assert fresh.title == "Fresh"
    assert fresh.organization == organization
    blank.refresh_from_db()
    assert blank.source_id == "portal:7"
    assert blank.title == "Filled"
    assert Workspace.objects.filter(pk=orphan.pk).exists()
    members.return_value.get_organization_workspaces.assert_called_once_with("12")


def test_sync_organization_workspaces_skips_deleted_spaces(settings, monkeypatch):
    """Spaces D6 reports as deleted are not stored; pending deletion ones are."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    members = MagicMock()
    members.return_value.get_organization_workspaces.return_value = [
        {"id": "1", "nom": "Live", "supprime": 0, "perimeter_is_deleted": 0},
        {"id": "2", "nom": "Deleted", "supprime": 1},
        {"id": "3", "nom": "Gone", "perimeter_is_deleted": True},
        {"id": "4", "nom": "Pending", "supprime": 0, "demandeSuppression": "2026"},
    ]
    members.return_value.get_workspaces.return_value = []
    members.return_value.get_locked_workspaces.return_value = []
    members.return_value.list_workspace_members.return_value = []
    monkeypatch.setattr("core.sources.resana.backend.ResanaTokenManager", MagicMock())
    monkeypatch.setattr("core.sources.resana.backend.ResanaMembersClient", members)

    SourceManager().sync_organization_workspaces(UserFactory(), "12")

    assert set(Workspace.objects.values_list("portal_id", flat=True)) == {"1", "4"}


def test_portal_sync_reuses_the_ged_workspace_by_uuid(settings):
    """A portal id that maps to a GED uuid updates that row instead of a second one."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    user = UserFactory()
    ged = WorkspaceFactory(
        source_id="02-01-abc",
        source_type="resana",
        title="Old",
        status=Workspace.Status.SUCCESS,
    )

    with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        members.return_value.get_organization_workspaces.return_value = [
            {"id": "4521", "nom": "Renamed", "figer": 0},
        ]
        members.return_value.get_workspaces.return_value = [
            {"slug": "4521", "name": "Renamed", "uuid": "02-01-abc"},
        ]
        members.return_value.get_locked_workspaces.return_value = []
        members.return_value.list_workspace_members.return_value = []
        SourceManager().sync_organization_workspaces(user, "12")

    ged.refresh_from_db()
    assert Workspace.objects.filter(source_type="resana").count() == 1
    assert ged.source_id == "02-01-abc"
    assert ged.portal_id == "4521"
    assert ged.title == "Renamed"
    assert ged.status == Workspace.Status.SUCCESS


def test_portal_sync_collapses_a_placeholder_into_the_ged_row(settings):
    """A portal: placeholder is deleted once the GED uuid is known."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    user = UserFactory()
    ged = WorkspaceFactory(
        source_id="02-01-abc",
        source_type="resana",
        title="Migrated",
        status=Workspace.Status.SUCCESS,
    )
    WorkspaceFactory(
        source_id="portal:4521",
        portal_id="4521",
        source_type="resana",
        title="Placeholder",
    )

    with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        members.return_value.get_organization_workspaces.return_value = [
            {"id": "4521", "nom": "Shared"},
        ]
        members.return_value.get_workspaces.return_value = [
            {"slug": "4521", "name": "Shared", "uuid": "02-01-abc"},
        ]
        members.return_value.get_locked_workspaces.return_value = []
        members.return_value.list_workspace_members.return_value = []
        SourceManager().sync_organization_workspaces(user, "12")

    assert Workspace.objects.filter(source_id="portal:4521").exists() is False
    ged.refresh_from_db()
    assert ged.portal_id == "4521"
    assert ged.title == "Shared"
    assert Workspace.objects.filter(source_type="resana").count() == 1


def test_portal_sync_fills_members_and_lock(settings):
    """Unmigrated portal rows get members and the figer lock from the org list.

    A later sync replaces the member list. A failed member call leaves it.
    """
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    user = UserFactory()
    first = [{"name": "Dupont", "firstName": "Anne", "email": "anne@example.com"}]
    second = [{"name": "Martin", "firstName": "Luc", "email": "luc@example.com"}]

    def sync(member_list):
        with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
            "core.sources.resana.backend.ResanaMembersClient"
        ) as members:
            members.return_value.get_organization_workspaces.return_value = [
                {"id": "7", "nom": "Frozen", "figer": 1},
            ]
            members.return_value.get_workspaces.return_value = []
            members.return_value.get_locked_workspaces.return_value = []
            members.return_value.list_workspace_members.side_effect = member_list
            SourceManager().sync_organization_workspaces(user, "12")

    sync([first])
    workspace = Workspace.objects.get(portal_id="7")
    assert workspace.source_id == "portal:7"
    assert workspace.is_source_locked is True
    assert workspace.members == first

    sync([second])
    workspace.refresh_from_db()
    assert workspace.members == second

    sync(requests.RequestException("portal down"))
    workspace.refresh_from_db()
    assert workspace.members == second


class _GedSource(AbstractSourceBackend):
    """One shared workspace whose organization id the test sets."""

    source_type = "fake"
    label = "Fake"
    organization_id = "12"

    def get_workspaces(self, user):
        return [
            SourceWorkspace(
                id="ws-org",
                title="With org",
                organization_id=self.organization_id,
                organization_name="Mairie",
            )
        ]

    def get_workspace_structure(self, workspace):
        return SourceFolder(name="root")

    def download_file(self, file, destination_path):
        pass


GED_SOURCE_PATH = f"{_GedSource.__module__}._GedSource"


def test_ged_reuses_the_portal_organization_when_the_ids_match(settings):
    """The same string on the portal and the GED stays one organization."""
    settings.SOURCE_BACKEND = GED_SOURCE_PATH
    _GedSource.organization_id = "12"
    portal = OrganizationFactory(source_id="12", name="Old")
    SourceManager().synchronize(UserFactory())

    assert Organization.objects.count() == 1
    portal.refresh_from_db()
    assert portal.name == "Mairie"
    assert Workspace.objects.get(source_id="ws-org").organization == portal


def test_ged_creates_a_row_when_its_id_differs(settings):
    """A GED id that is not the portal id stays its own organization."""
    settings.SOURCE_BACKEND = GED_SOURCE_PATH
    _GedSource.organization_id = "03-01-abc"
    OrganizationFactory(source_id="12", portal_id="12", name="Mairie")
    SourceManager().synchronize(UserFactory())

    assert Organization.objects.count() == 2
    created = Organization.objects.get(source_id="03-01-abc")
    assert created.portal_id is None
    assert created.name == "Mairie"


class _ResanaListing(ResanaSourceBackend):
    """Resana reconciliation with a fixed GED listing, no HTTP call."""

    listing: list[SourceWorkspace] = []

    def get_workspaces(self, user):
        return list(self.listing)


RESANA_LISTING_PATH = f"{_ResanaListing.__module__}._ResanaListing"


def _run(workspace, task_id):
    return ExtraTaskInfo.objects.create(
        task_result=TaskResult.objects.create(task_id=task_id),
        workspace=workspace,
    )


def test_animator_sync_adopts_the_placeholder_of_an_org_sync(settings):
    """The GED row takes over the placeholder instead of colliding on portal_id."""
    settings.SOURCE_BACKEND = RESANA_LISTING_PATH
    organization = OrganizationFactory(source_id="12", portal_id="12")
    members = [{"name": "Dupont", "firstName": "Anne", "email": "anne@example.com"}]
    placeholder = WorkspaceFactory(
        source_id="portal:4521",
        portal_id="4521",
        source_type="resana",
        title="Shared",
        organization=organization,
        members=members,
        is_source_locked=True,
    )
    _ResanaListing.listing = [
        SourceWorkspace(id="02-01-abc", title="Shared", portal_id="4521")
    ]
    user = UserFactory()

    SourceManager().synchronize(user)

    workspace = Workspace.objects.get(portal_id="4521")
    assert workspace.pk == placeholder.pk
    assert workspace.source_id == "02-01-abc"
    assert workspace.organization == organization
    assert workspace.members == members
    assert workspace.is_source_locked is True
    assert list(user.workspaces.all()) == [workspace]
    assert Workspace.objects.count() == 1


def test_animator_sync_merges_the_placeholder_into_the_ged_row(settings):
    """A GED row stored before the org sync absorbs the placeholder."""
    settings.SOURCE_BACKEND = RESANA_LISTING_PATH
    organization = OrganizationFactory(source_id="12", portal_id="12")
    ged = WorkspaceFactory(source_id="02-01-abc", source_type="resana")
    placeholder = WorkspaceFactory(
        source_id="portal:4521",
        portal_id="4521",
        source_type="resana",
        organization=organization,
        members=[{"name": "Dupont", "firstName": "", "email": "d@example.com"}],
    )
    run = _run(placeholder, "task-placeholder")
    _ResanaListing.listing = [
        SourceWorkspace(id="02-01-abc", title="Shared", portal_id="4521")
    ]

    SourceManager().synchronize(UserFactory())

    ged.refresh_from_db()
    run.refresh_from_db()
    assert not Workspace.objects.filter(pk=placeholder.pk).exists()
    assert ged.portal_id == "4521"
    assert ged.organization == organization
    assert ged.members == placeholder.members
    assert run.workspace_id == ged.pk


def test_portal_sync_keeps_a_migrated_row_whose_portal_id_moved(settings):
    """A real GED row is never deleted: only its stale portal id is cleared."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    old = WorkspaceFactory(
        source_id="02-01-old",
        portal_id="4521",
        source_type="resana",
        status=Workspace.Status.SUCCESS,
    )
    run = _run(old, "task-old")

    with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        members.return_value.get_organization_workspaces.return_value = [
            {"id": "4521", "nom": "Shared"},
        ]
        members.return_value.get_workspaces.return_value = [
            {"slug": "4521", "name": "Shared", "uuid": "02-01-new"},
        ]
        members.return_value.get_locked_workspaces.return_value = []
        members.return_value.list_workspace_members.return_value = []
        SourceManager().sync_organization_workspaces(UserFactory(), "12")

    old.refresh_from_db()
    assert old.portal_id is None
    assert old.status == Workspace.Status.SUCCESS
    assert ExtraTaskInfo.objects.filter(pk=run.pk, workspace=old).exists()
    assert Workspace.objects.get(portal_id="4521").source_id == "02-01-new"


def test_portal_sync_keeps_the_portal_id_of_a_stored_organization(settings):
    """A GED organization refreshed by its id does not get it as portal id."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    organization = OrganizationFactory(source_id="03-01-abc", portal_id=None)

    with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        members.return_value.get_organization_workspaces.return_value = []
        SourceManager().sync_organization_workspaces(UserFactory(), "03-01-abc")

    organization.refresh_from_db()
    assert organization.portal_id is None
    assert organization.last_sync is not None


def test_portal_sync_reads_the_portal_by_its_portal_id(settings, monkeypatch):
    """An organization keyed by a GED uuid is listed on the portal by portal_id."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    organization = OrganizationFactory(source_id="03-01-abc", portal_id="42")
    members = MagicMock()
    members.return_value.get_organization_workspaces.return_value = []
    monkeypatch.setattr("core.sources.resana.backend.ResanaTokenManager", MagicMock())
    monkeypatch.setattr("core.sources.resana.backend.ResanaMembersClient", members)

    SourceManager().sync_organization_workspaces(UserFactory(), "03-01-abc")

    members.return_value.get_organization_workspaces.assert_called_once_with("42")
    organization.refresh_from_db()
    assert organization.last_sync is not None


def test_member_calls_keep_the_request_retry_cap(settings):
    """Member list calls still honour limited_retries()."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    caps = []

    def list_members(portal_id):
        caps.append(_max_attempts_cap.get())
        return [{"name": portal_id, "firstName": "", "email": ""}]

    with patch("core.sources.resana.backend.ResanaTokenManager"), patch(
        "core.sources.resana.backend.ResanaMembersClient"
    ) as members:
        members.return_value.get_organization_workspaces.return_value = [
            {"id": str(index), "nom": f"Space {index}"} for index in range(20)
        ]
        members.return_value.get_workspaces.return_value = []
        members.return_value.get_locked_workspaces.return_value = []
        members.return_value.list_workspace_members.side_effect = list_members
        with limited_retries(max_attempts=1):
            SourceManager().sync_organization_workspaces(UserFactory(), "12")

    assert caps == [1] * 20
    assert Workspace.objects.get(portal_id="7").members[0]["name"] == "7"


def test_canonical_portal_workspace_locks_the_portal_id_until_commit():
    """Both syncs take the same advisory lock, so they cannot create one space twice."""

    def advisory_locks():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
            return cursor.fetchone()[0]

    before = advisory_locks()
    with transaction.atomic():
        canonical_portal_workspace("4521", None)
        assert advisory_locks() == before + 1


def _sync_organization(monkeypatch, settings, spaces, members_by_id=None):
    """Run an org sync of organization 12 where the admin belongs to no space."""
    settings.RESANA_WEB_ENDPOINT = "https://resana.example"
    settings.SOURCE_BACKEND = RESANA_BACKEND
    members = MagicMock()
    members.return_value.get_organization_workspaces.return_value = spaces
    members.return_value.get_workspaces.return_value = []
    members.return_value.get_locked_workspaces.return_value = []
    members.return_value.list_workspace_members.side_effect = lambda portal_id: (
        members_by_id or {}
    ).get(portal_id, [])
    monkeypatch.setattr("core.sources.resana.backend.ResanaTokenManager", MagicMock())
    monkeypatch.setattr("core.sources.resana.backend.ResanaMembersClient", members)
    SourceManager().sync_organization_workspaces(UserFactory(), "12")


def test_org_sync_links_a_migrated_ged_row_by_its_lock_slug(monkeypatch, settings):
    """A row migrated before portal ids existed is found by the slug its run stored.

    The placeholder a previous org sync stored is merged into it, so the
    admin list shows the migration instead of a space never migrated.
    """
    ged = WorkspaceFactory(
        source_id="02-01-abc",
        source_type="resana",
        title="Old name",
        status=Workspace.Status.SUCCESS,
        source_lock_state={"slug": "4521"},
    )
    WorkspaceFactory(source_id="portal:4521", portal_id="4521", source_type="resana")

    _sync_organization(monkeypatch, settings, [{"id": "4521", "nom": "Renamed"}])

    ged.refresh_from_db()
    assert ged.portal_id == "4521"
    assert ged.organization.source_id == "12"
    assert ged.status == Workspace.Status.SUCCESS
    assert not Workspace.objects.filter(source_id="portal:4521").exists()


def test_org_sync_links_a_ged_row_by_title_and_member(monkeypatch, settings):
    """Without a stored slug, the same title and a member user link the row."""
    animator = UserFactory(email="Anim@Example.com")
    ged = WorkspaceFactory(source_id="02-01-abc", source_type="resana", title="Projet")
    animator.workspaces.add(ged)

    _sync_organization(
        monkeypatch,
        settings,
        [{"id": "4521", "nom": "Projet"}],
        {"4521": [{"name": "A", "email": "anim@example.com"}]},
    )

    ged.refresh_from_db()
    assert ged.portal_id == "4521"
    assert Workspace.objects.filter(source_type="resana").count() == 1


@pytest.mark.parametrize(
    "case",
    ["homonym_in_organization", "no_member_user", "migrated_as_another_space"],
)
def test_org_sync_links_no_ged_row_when_the_match_is_unsure(
    monkeypatch, settings, case
):
    """A doubtful match stores a placeholder and leaves the GED row as is."""
    animator = UserFactory(email="anim@example.com")
    ged = WorkspaceFactory(
        source_id="02-01-abc",
        source_type="resana",
        title="Projet",
        source_lock_state=(
            {"slug": "999"} if case == "migrated_as_another_space" else {}
        ),
    )
    animator.workspaces.add(ged)
    spaces = [{"id": "4521", "nom": "Projet"}]
    if case == "homonym_in_organization":
        spaces.append({"id": "4522", "nom": "Projet"})
    email = "other@example.com" if case == "no_member_user" else "anim@example.com"
    members_by_id = {
        portal_id: [{"name": "A", "email": email}] for portal_id in ("4521", "4522")
    }

    _sync_organization(monkeypatch, settings, spaces, members_by_id)

    ged.refresh_from_db()
    assert ged.portal_id is None
    assert Workspace.objects.filter(source_id="portal:4521").exists()


def _locked_elsewhere(organization_pk) -> bool:
    """True when another transaction holds the row lock of this organization."""
    result = {}

    def probe():
        try:
            with transaction.atomic():
                list(
                    Organization.objects.select_for_update(nowait=True).filter(
                        pk=organization_pk
                    )
                )
            result["locked"] = False
        except DatabaseError:
            result["locked"] = True
        finally:
            connection.close()

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    return result["locked"]


@pytest.mark.django_db(transaction=True)
def test_org_sync_locks_a_merged_row_named_by_its_portal_id(monkeypatch, settings):
    """A refresh queued under the portal id holds the lock of the merged row."""
    organization = OrganizationFactory(source_id="03-01-abc", portal_id="12")
    locked = []
    upsert = ResanaSourceBackend.upsert_organization_workspace

    def checked_upsert(self, org, source_ws):
        locked.append(_locked_elsewhere(organization.pk))
        return upsert(self, org, source_ws)

    monkeypatch.setattr(
        ResanaSourceBackend, "upsert_organization_workspace", checked_upsert
    )

    _sync_organization(monkeypatch, settings, [{"id": "4521", "nom": "Shared"}])

    assert locked == [True]
    assert Organization.objects.count() == 1
    assert Workspace.objects.get(portal_id="4521").organization == organization


@pytest.mark.django_db(transaction=True)
def test_animator_sync_locks_the_organization_before_the_space(monkeypatch, settings):
    """The organization is locked before the space lock, as in the org refresh.

    The other order deadlocks with a refresh of the same organization.
    """
    settings.SOURCE_BACKEND = RESANA_LISTING_PATH
    portal = OrganizationFactory(source_id="12", portal_id="12")
    WorkspaceFactory(
        source_id="02-01-abc",
        portal_id="4521",
        source_type="resana",
        organization=portal,
    )
    _ResanaListing.listing = [
        SourceWorkspace(
            id="02-01-abc",
            title="Shared",
            portal_id="4521",
            organization_id="03-01-abc",
        )
    ]
    locked = []
    real = canonical_portal_workspace

    def checked(portal_id, ged_uuid):
        locked.append(_locked_elsewhere(portal.pk))
        return real(portal_id, ged_uuid)

    monkeypatch.setattr(
        "core.sources.resana.backend.canonical_portal_workspace", checked
    )

    SourceManager().synchronize(UserFactory())

    assert locked == [True]


def test_animator_sync_gives_the_ged_id_of_a_shared_space(settings):
    """A space linked by the org sync pairs its portal and GED organization ids.

    The GED payload carries no name: the pair does not need one.
    """
    settings.SOURCE_BACKEND = RESANA_LISTING_PATH
    portal = OrganizationFactory(source_id="12", portal_id="12", name="Mairie")
    space = WorkspaceFactory(
        source_id="02-01-abc",
        portal_id="4521",
        source_type="resana",
        organization=portal,
    )
    _ResanaListing.listing = [
        SourceWorkspace(
            id="02-01-abc",
            title="Shared",
            portal_id="4521",
            organization_id="03-01-abc",
        )
    ]

    SourceManager().synchronize(UserFactory())

    portal.refresh_from_db()
    space.refresh_from_db()
    assert list(Organization.objects.all()) == [portal]
    assert portal.source_id == "03-01-abc"
    assert portal.portal_id == "12"
    assert portal.name == "Mairie"
    assert space.organization == portal


def test_animator_sync_merges_the_portal_row_into_the_ged_row(settings):
    """A GED row stored first takes the portal id, admins and spaces of its pair."""
    settings.SOURCE_BACKEND = RESANA_LISTING_PATH
    admin = UserFactory()
    ged = OrganizationFactory(source_id="03-01-abc", portal_id=None, name="GED")
    ged_only = WorkspaceFactory(source_id="02-01-ged", organization=ged)
    portal = OrganizationFactory(source_id="12", portal_id="12", name="Mairie")
    portal.admins.add(admin)
    shared = WorkspaceFactory(
        source_id="02-01-abc",
        portal_id="4521",
        source_type="resana",
        organization=portal,
    )
    portal_only = WorkspaceFactory(source_id="portal:4522", organization=portal)
    _ResanaListing.listing = [
        SourceWorkspace(
            id="02-01-abc",
            title="Shared",
            portal_id="4521",
            organization_id="03-01-abc",
        )
    ]

    SourceManager().synchronize(UserFactory())

    assert list(Organization.objects.all()) == [ged]
    ged.refresh_from_db()
    assert ged.portal_id == "12"
    assert ged.name == "Mairie"
    assert list(ged.admins.all()) == [admin]
    for space in (ged_only, shared, portal_only):
        space.refresh_from_db()
        assert space.organization == ged


def test_animator_sync_pairs_homonyms_by_their_shared_space(settings):
    """Two licences of one name: each GED id goes to the licence of its space."""
    settings.SOURCE_BACKEND = RESANA_LISTING_PATH
    licence_a = OrganizationFactory(source_id="12", portal_id="12", name="Mairie")
    licence_b = OrganizationFactory(source_id="13", portal_id="13", name="Mairie")
    WorkspaceFactory(
        source_id="02-01-b",
        portal_id="4600",
        source_type="resana",
        organization=licence_b,
    )
    _ResanaListing.listing = [
        SourceWorkspace(
            id="02-01-b",
            title="Of B",
            portal_id="4600",
            organization_id="03-01-b",
            organization_name="Mairie",
        )
    ]

    SourceManager().synchronize(UserFactory())

    licence_a.refresh_from_db()
    licence_b.refresh_from_db()
    assert licence_a.source_id == "12"
    assert licence_b.source_id == "03-01-b"
    assert Organization.objects.count() == 2
