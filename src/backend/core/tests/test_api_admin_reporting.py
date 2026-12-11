"""Tests for the organization admin reporting API."""

from django.core.cache import cache
from django.utils import timezone

import pytest
import requests
from django_celery_results.models import TaskResult

from core import factories
from core.admin_reporting import (
    admin_workspaces,
    annotate_admin_workspaces,
    organization_stats,
    validate_list_params,
)
from core.backends.organization_sync import (
    claim_organization_sync,
    organization_sync_lock_key,
)
from core.models import ExtraTaskInfo, FeatureFlag, MigrationRun, Workspace
from core.processing.tasks import sync_organization_workspaces
from core.sources.resana.resana_members_client import ResanaPortalError
from core.sources.resana.token_manager import ResanaTokenExpired, ResanaTokenManager

from main.celery_app import app

pytestmark = pytest.mark.django_db

CONTEXT = "/api/v1.0/admin/context"
WORKSPACES = "/api/v1.0/admin/workspaces"


@pytest.fixture
def enable_admin_reporting():
    """Turn the admin reporting flag on. No Resana session is involved."""
    FeatureFlag.objects.update_or_create(
        name=FeatureFlag.Name.ADMIN_REPORTING,
        defaults={"is_active": True},
    )


@pytest.fixture
def disable_admin_reporting():
    """Turn the admin reporting flag off."""
    FeatureFlag.objects.update_or_create(
        name=FeatureFlag.Name.ADMIN_REPORTING,
        defaults={"is_active": False},
    )


@pytest.fixture(name="extra_task")
def fixture_extra_task():
    """Create a TaskResult and ExtraTaskInfo for a workspace."""

    def create(  # noqa: PLR0913  # pylint: disable=too-many-arguments
        workspace, task_id, status="SUCCESS", report=None, check_passed=None, run=None
    ):
        return ExtraTaskInfo.objects.create(
            workspace=workspace,
            migration_run=run,
            task_result=TaskResult.objects.create(
                task_id=task_id,
                status=status,
                date_done=timezone.now(),
            ),
            integrity_report=report or {},
            integrity_check_passed=check_passed,
            has_integrity_check_passed=check_passed,
        )

    return create


@pytest.fixture(name="managers_url")
def fixture_managers_url():
    """URL of the managers modal for one workspace."""

    def url(workspace):
        return f"/api/v1.0/admin/workspaces/{workspace.id}/managers"

    return url


def reporting(test):
    """Apply the feature flag fixture without a pylint-visible argument."""
    return pytest.mark.usefixtures("enable_admin_reporting")(test)


def test_context_anonymous(client):
    """Anonymous users are refused before the flag is considered."""
    response = client.get(CONTEXT)
    assert response.status_code == 401


@pytest.mark.usefixtures("disable_admin_reporting")
def test_context_flag_off(client):
    """An inactive flag refuses the route."""
    user = factories.UserFactory()
    client.force_login(user)
    response = client.get(CONTEXT)
    assert response.status_code == 403
    assert response.json()["error_name"] == "FeatureNotEnabled"


def test_context_flag_missing(client):
    """A missing flag row stays disabled, unlike is_feature()."""
    FeatureFlag.objects.filter(name=FeatureFlag.Name.ADMIN_REPORTING).delete()
    user = factories.UserFactory()
    client.force_login(user)
    response = client.get(CONTEXT)
    assert response.status_code == 403
    assert response.json()["error_name"] == "FeatureNotEnabled"


@reporting
def test_context_without_organization(client):
    """No administered organization means the non-admin screen, without calling Resana."""
    user = factories.UserFactory()
    client.force_login(user)
    response = client.get(CONTEXT)
    assert response.status_code == 200
    assert response.json() == {
        "is_organization_admin": False,
        "features": {"admin_reporting": True},
        "user": {"name": None, "email": user.email},
        "organizations": [],
    }


@reporting
def test_context_lists_administered_organizations(client):
    """Only organizations the user administers are listed, by name."""
    user = factories.UserFactory()
    client.force_login(user)
    synced = timezone.now()
    alpha = factories.OrganizationFactory(
        name="Alpha",
        source_id="org-alpha",
        last_sync=synced,
    )
    beta = factories.OrganizationFactory(
        name="Beta",
        source_id="org-beta",
    )
    factories.OrganizationFactory(name="Gamma", source_id="org-gamma")
    alpha.admins.add(user)
    beta.admins.add(user)

    response = client.get(CONTEXT)

    assert response.status_code == 200
    body = response.json()
    assert body["is_organization_admin"] is True
    assert [org["id"] for org in body["organizations"]] == ["org-alpha", "org-beta"]
    assert body["organizations"][0]["name"] == "Alpha"
    assert body["organizations"][0]["last_sync"] is not None
    assert body["organizations"][1]["last_sync"] is None


@reporting
def test_workspaces_exclude_other_organizations(client):
    """The list is the chosen organization only, including its eligible count."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory(source_id="mine")
    other = factories.OrganizationFactory(source_id="other")
    org.admins.add(user)
    factories.WorkspaceFactory(organization=org, title="Mine")
    factories.WorkspaceFactory(organization=other, title="Other")
    factories.WorkspaceFactory(title="Loose")

    response = client.get(WORKSPACES, {"organization": "mine"})

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["eligible_count"] == 1
    assert [row["title"] for row in body["results"]] == ["Mine"]


@reporting
def test_workspaces_hides_unknown_and_foreign_organizations(client):
    """Unknown and non-administered organizations answer the same refusal."""
    user = factories.UserFactory()
    client.force_login(user)
    factories.OrganizationFactory(source_id="secret")

    foreign = client.get(WORKSPACES, {"organization": "secret"})
    missing = client.get(WORKSPACES, {"organization": "missing"})
    absent = client.get(WORKSPACES)

    assert foreign.json()["error_name"] == "NotOrganizationAdmin"
    assert missing.json()["error_name"] == "NotOrganizationAdmin"
    assert absent.json()["error_name"] == "InvalidQueryParam"


@reporting
def test_workspaces_pagination(client):
    """page_size follows the contract and does not use the global page of 1000."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    for index in range(26):
        factories.WorkspaceFactory(organization=org, title=f"Space {index:02d}")

    first = client.get(
        WORKSPACES, {"organization": org.source_id, "page_size": "25"}
    ).json()
    second = client.get(
        WORKSPACES,
        {"organization": org.source_id, "page_size": "25", "page": "2"},
    ).json()

    assert first["count"] == 26
    assert len(first["results"]) == 25
    assert first["next"]
    assert len(second["results"]) == 1
    assert second["previous"]


@reporting
def test_workspaces_reject_bad_query_params(client):
    """page_size, ordering and filters outside the contract are refused."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)

    for params in (
        {"page_size": "10"},
        {"ordering": "target"},
        {"status": "SUCCESS"},
        {"connected": "maybe"},
    ):
        response = client.get(WORKSPACES, {"organization": org.source_id, **params})
        assert response.status_code == 403
        assert response.json()["error_name"] == "InvalidQueryParam"


@reporting
def test_eligible_count_ignores_migrated_and_pending(client):
    """NONE and FAILURE can be launched. SUCCESS and PENDING cannot."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    factories.WorkspaceFactory(organization=org, title="Todo")
    failed = factories.WorkspaceFactory(organization=org, title="Failed")
    factories.MigrationRunFactory(
        workspace=failed,
        destination="drive",
        status=MigrationRun.Status.FAILURE,
    )
    done = factories.WorkspaceFactory(organization=org, title="Done")
    factories.MigrationRunFactory(
        workspace=done,
        destination="drive",
        status=MigrationRun.Status.SUCCESS,
    )
    pending = factories.WorkspaceFactory(organization=org, title="Pending")
    factories.MigrationRunFactory(
        workspace=pending,
        destination="drive",
        status=MigrationRun.Status.PENDING,
    )

    everything = client.get(WORKSPACES, {"organization": org.source_id}).json()
    assert everything["count"] == 4
    assert everything["eligible_count"] == 2

    not_migrated = client.get(
        WORKSPACES, {"organization": org.source_id, "status": "not_migrated"}
    ).json()
    assert not_migrated["count"] == 2
    assert not_migrated["eligible_count"] == 2
    assert {row["title"] for row in not_migrated["results"]} == {"Todo", "Failed"}

    migrated = client.get(
        WORKSPACES, {"organization": org.source_id, "status": "migrated"}
    ).json()
    assert migrated["count"] == 1
    assert migrated["eligible_count"] == 0
    assert migrated["results"][0]["target"] == "drive"
    assert migrated["results"][0]["status"] == "SUCCESS"


@reporting
def test_gap_from_refused_files(client):
    """Refused files turn a successful migration into GAP."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    workspace = factories.WorkspaceFactory(organization=org, title="Avec écart")
    factories.MigrationRunFactory(
        workspace=workspace,
        destination="drive",
        status=MigrationRun.Status.SUCCESS,
        upload_errors=[{"destination": "drive", "path": "a.txt", "error": "rejected"}],
    )

    body = client.get(
        WORKSPACES, {"organization": org.source_id, "status": "GAP"}
    ).json()

    assert body["count"] == 1
    assert body["eligible_count"] == 0
    assert body["results"][0]["status"] == "GAP"
    assert body["results"][0]["target"] == "drive"


@reporting
def test_gap_from_integrity_exposes_counts_and_origin(client, extra_task):
    """A failed integrity check is GAP and exposes the latest successful run."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    workspace = factories.WorkspaceFactory(organization=org, title="Contrôle")
    run = factories.MigrationRunFactory(
        workspace=workspace,
        destination="archive",
        status=MigrationRun.Status.SUCCESS,
    )
    extra_task(
        workspace,
        "gap-1",
        run=run,
        check_passed=False,
        report={
            "summary": {
                "source_files_count": 4,
                "migrated_files_count": 3,
                "sent_files_count": 3,
            },
            "files": [],
        },
    )

    row = client.get(WORKSPACES, {"organization": org.source_id}).json()["results"][0]

    assert row["status"] == "GAP"
    assert row["target"] == "archive"
    assert row["origin"] == "manager"
    assert row["source_files_count"] == 4
    assert row["migrated_files_count"] == 3
    assert row["migrated_at"] is not None
    assert row["queue"] is None


@reporting
def test_file_counts_coerce_report_strings_to_integers(client, extra_task):
    """A count stored as a JSON string becomes an integer. No report stays null."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    counted = factories.WorkspaceFactory(organization=org, title="Compté")
    extra_task(
        counted,
        "counts-1",
        report={
            "summary": {
                "source_files_count": "12",
                "migrated_files_count": "7",
            },
            "files": [],
        },
    )
    factories.WorkspaceFactory(organization=org, title="Sans rapport")

    rows = {
        row["title"]: row
        for row in client.get(WORKSPACES, {"organization": org.source_id}).json()[
            "results"
        ]
    }

    assert rows["Compté"]["source_files_count"] == 12
    assert rows["Compté"]["migrated_files_count"] == 7
    assert rows["Sans rapport"]["source_files_count"] is None
    assert rows["Sans rapport"]["migrated_files_count"] is None


@reporting
def test_search_ignores_accents_and_matches_managers(client):
    """Search matches a title without its accents, and a manager's full name."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    factories.WorkspaceFactory(organization=org, title="Comité été")
    factories.WorkspaceFactory(organization=org, title="Budget")
    factories.WorkspaceFactory(
        organization=org,
        title="Autre",
        members=[
            {
                "name": "Martin",
                "firstName": "Claire",
                "email": "claire.martin@dgad.gouv.fr",
            }
        ],
    )

    by_title = client.get(
        WORKSPACES, {"organization": org.source_id, "search": "ete"}
    ).json()
    by_name = client.get(
        WORKSPACES, {"organization": org.source_id, "search": "Claire Martin"}
    ).json()

    assert [row["title"] for row in by_title["results"]] == ["Comité été"]
    assert [row["title"] for row in by_name["results"]] == ["Autre"]


@reporting
def test_connected_count_matches_a_linked_user(client):
    """A manager is connected when a user with the same email holds the space."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    workspace = factories.WorkspaceFactory(
        organization=org,
        members=[
            {
                "name": "Martin",
                "firstName": "Claire",
                "email": "Claire.Martin@dgad.gouv.fr",
            },
            {
                "name": "Roux",
                "firstName": "Paul",
                "email": "paul.roux@dgad.gouv.fr",
            },
        ],
    )
    manager = factories.UserFactory(email="claire.martin@dgad.gouv.fr")
    manager.workspaces.add(workspace)

    row = client.get(WORKSPACES, {"organization": org.source_id}).json()["results"][0]
    connected = client.get(
        WORKSPACES, {"organization": org.source_id, "connected": "yes"}
    ).json()
    disconnected = client.get(
        WORKSPACES, {"organization": org.source_id, "connected": "no"}
    ).json()

    assert row["connected_count"] == 1
    assert row["managers_count"] == 2
    assert row["origin"] is None
    assert connected["count"] == 1
    assert disconnected["count"] == 0


@reporting
def test_queue_follows_the_latest_task(client, extra_task):
    """A pending space is running only once its latest task has started."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    running = factories.WorkspaceFactory(organization=org, title="Running")
    factories.MigrationRunFactory(
        workspace=running,
        destination="drive",
        status=MigrationRun.Status.PENDING,
    )
    extra_task(running, "run", status="STARTED")
    queued = factories.WorkspaceFactory(organization=org, title="Queued")
    factories.MigrationRunFactory(
        workspace=queued,
        destination="drive",
        status=MigrationRun.Status.PENDING,
    )
    extra_task(queued, "wait", status="PENDING")

    rows = {
        row["title"]: row
        for row in client.get(
            WORKSPACES, {"organization": org.source_id, "status": "PENDING"}
        ).json()["results"]
    }

    assert rows["Running"]["queue"] == "running"
    assert rows["Queued"]["queue"] == "queued"


@reporting
def test_origin_admin_matches_nothing(client, extra_task):
    """Administrator launches are not recorded yet."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    workspace = factories.WorkspaceFactory(organization=org)
    run = factories.MigrationRunFactory(workspace=workspace, destination="drive")
    extra_task(workspace, "by-manager", run=run)

    admin = client.get(
        WORKSPACES, {"organization": org.source_id, "origin": "admin"}
    ).json()
    manager = client.get(
        WORKSPACES, {"organization": org.source_id, "origin": "manager"}
    ).json()

    assert admin["count"] == 0
    assert manager["count"] == 1


@reporting
@pytest.mark.parametrize(
    ("ordering", "expected"),
    [
        ("status", ["Failed", "Never", "Running", "Done"]),
        ("-status", ["Done", "Running", "Never", "Failed"]),
    ],
)
def test_ordering_on_status_follows_the_run_shown(client, ordering, expected):
    """status sorts on the status of the run shown, not the Workspace column."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    # The Workspace columns say the opposite of the runs.
    for title, column, run_status in [
        ("Done", "NONE", MigrationRun.Status.SUCCESS),
        ("Never", "SUCCESS", None),
        ("Failed", "SUCCESS", MigrationRun.Status.FAILURE),
        ("Running", "FAILURE", MigrationRun.Status.PROCESSING),
    ]:
        workspace = factories.WorkspaceFactory(
            organization=org, title=title, status=column
        )
        if run_status:
            factories.MigrationRunFactory(
                workspace=workspace, destination="drive", status=run_status
            )

    results = client.get(
        WORKSPACES, {"organization": org.source_id, "ordering": ordering}
    ).json()["results"]

    assert [row["title"] for row in results] == expected


def _reporting_org(client):
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    return org


def _count(client, org, **params):
    return client.get(WORKSPACES, {"organization": org.source_id, **params}).json()[
        "count"
    ]


@reporting
def test_a_cleared_run_counts_as_never_migrated(client, extra_task):
    """A cleared run is hidden: no status, date nor origin, in the list, the
    filters and the stats."""
    org = _reporting_org(client)
    workspace = factories.WorkspaceFactory(organization=org)
    run = factories.MigrationRunFactory(
        workspace=workspace, destination="drive", status=MigrationRun.Status.CLEARED
    )
    extra_task(workspace, "cleared", run=run)

    row = client.get(WORKSPACES, {"organization": org.source_id}).json()["results"][0]
    stats = client.get(STATS, {"organization": org.source_id}).json()

    assert (row["status"], row["migrated_at"], row["origin"]) == ("NONE", None, None)
    assert _count(client, org, status="not_migrated") == 1
    assert _count(client, org, status="NONE") == 1
    assert _count(client, org, origin="manager") == 0
    assert (stats["not_migrated"], stats["drive"]) == (1, 0)


@reporting
def test_a_processing_run_counts_as_pending(client, extra_task):
    """A run still processing is PENDING, without a migration date, even once
    its task succeeded (a Resana run waits for its import job)."""
    org = _reporting_org(client)
    workspace = factories.WorkspaceFactory(organization=org)
    run = factories.MigrationRunFactory(
        workspace=workspace,
        destination="resana",
        status=MigrationRun.Status.PROCESSING,
    )
    extra_task(workspace, "job-queued", status="SUCCESS", run=run)

    row = client.get(WORKSPACES, {"organization": org.source_id}).json()["results"][0]
    stats = client.get(STATS, {"organization": org.source_id}).json()

    assert (row["status"], row["migrated_at"], row["origin"]) == (
        "PENDING",
        None,
        "manager",
    )
    assert _count(client, org, status="PENDING") == 1
    assert (stats["pending"], stats["not_migrated"]) == (1, 0)


@reporting
def test_locked_filter_uses_source_lock(client):
    """A workspace locked on the source is listed as LOCKED."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    factories.WorkspaceFactory(organization=org, title="Open")
    factories.WorkspaceFactory(organization=org, title="Frozen", is_source_locked=True)

    body = client.get(
        WORKSPACES, {"organization": org.source_id, "status": "LOCKED"}
    ).json()

    assert body["count"] == 1
    assert body["results"][0]["title"] == "Frozen"
    assert body["results"][0]["status"] == "LOCKED"
    assert body["eligible_count"] == 1


@reporting
def test_locked_none_is_not_counted_as_not_migrated(client):
    """A frozen workspace that has not started is LOCKED, not not-migrated.

    FAILURE still wins over the lock, so a failed frozen workspace stays
    launchable. The default list excludes the LOCKED row from eligible_count.
    """
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    factories.WorkspaceFactory(organization=org, title="Open")
    factories.WorkspaceFactory(organization=org, title="Frozen", is_source_locked=True)
    failed = factories.WorkspaceFactory(
        organization=org, title="Failed", is_source_locked=True
    )
    factories.MigrationRunFactory(
        workspace=failed,
        destination="drive",
        status=MigrationRun.Status.FAILURE,
    )

    everything = client.get(WORKSPACES, {"organization": org.source_id}).json()
    assert everything["count"] == 3
    assert everything["eligible_count"] == 2

    not_migrated = client.get(
        WORKSPACES, {"organization": org.source_id, "status": "not_migrated"}
    ).json()
    assert not_migrated["count"] == 2
    assert {row["title"] for row in not_migrated["results"]} == {"Open", "Failed"}
    assert not_migrated["eligible_count"] == 2

    locked = client.get(
        WORKSPACES, {"organization": org.source_id, "status": "LOCKED"}
    ).json()
    assert locked["count"] == 1
    assert locked["results"][0]["title"] == "Frozen"
    assert locked["eligible_count"] == 1


@reporting
def test_none_filter_leaves_out_rows_shown_as_locked(client):
    """status=NONE returns only rows the list displays as NONE."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    factories.WorkspaceFactory(organization=org, title="Open")
    factories.WorkspaceFactory(organization=org, title="Frozen", is_source_locked=True)

    body = client.get(
        WORKSPACES, {"organization": org.source_id, "status": "NONE"}
    ).json()

    assert body["count"] == 1
    assert [row["status"] for row in body["results"]] == ["NONE"]
    assert body["results"][0]["title"] == "Open"


@reporting
def test_target_uses_the_destination_that_matches_the_status(client):
    """When both destinations are set, the one carrying the aggregate status wins."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    workspace = factories.WorkspaceFactory(organization=org, title="Deux cibles")
    factories.MigrationRunFactory(
        workspace=workspace,
        destination="drive",
        status=MigrationRun.Status.SUCCESS,
    )
    factories.MigrationRunFactory(
        workspace=workspace,
        destination="archive",
        status=MigrationRun.Status.FAILURE,
    )

    row = client.get(WORKSPACES, {"organization": org.source_id}).json()["results"][0]

    assert row["target"] == "archive"
    assert row["status"] == "FAILURE"


@reporting
def test_workspaces_ordered_by_title_by_default(client):
    """The default order is the title, ascending."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    factories.WorkspaceFactory(organization=org, title="Bravo")
    factories.WorkspaceFactory(organization=org, title="Alpha")

    titles = [
        row["title"]
        for row in client.get(WORKSPACES, {"organization": org.source_id}).json()[
            "results"
        ]
    ]

    assert titles == ["Alpha", "Bravo"]


SYNCHRONIZE = "/api/v1.0/admin/organizations/{source_id}/synchronize"
ORGANIZATIONS_SYNCHRONIZE = "/api/v1.0/admin/organizations/synchronize"


def test_synchronize_anonymous(client):
    """Anonymous users are refused before the flag is considered."""
    response = client.post(SYNCHRONIZE.format(source_id="12"))
    assert response.status_code == 401


@pytest.mark.usefixtures("disable_admin_reporting")
def test_synchronize_flag_off(client):
    """An inactive flag refuses the route."""
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(source_id="12")
    organization.admins.add(user)
    response = client.post(SYNCHRONIZE.format(source_id="12"))
    assert response.status_code == 403
    assert response.json()["error_name"] == "FeatureNotEnabled"


@reporting
def test_synchronize_refuses_an_organization_the_user_does_not_administer(client):
    """A foreign organization and an unknown id answer the same error."""
    user = factories.UserFactory()
    client.force_login(user)
    foreign = factories.OrganizationFactory(source_id="12")
    foreign.admins.add(factories.UserFactory())
    response = client.post(SYNCHRONIZE.format(source_id="12"))
    assert response.status_code == 403
    assert response.json()["error_name"] == "NotOrganizationAdmin"
    missing = client.post(SYNCHRONIZE.format(source_id="missing"))
    assert missing.status_code == 403
    assert missing.json()["error_name"] == "NotOrganizationAdmin"


@pytest.fixture(name="local_cache")
def fixture_local_cache(settings):
    """An in-memory cache, so the sync lock does not need Redis."""
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "admin-org-sync",
        }
    }
    # The in-memory store outlives the test: drop a lock an earlier test held.
    cache.clear()


class _ResanaSource:  # pylint: disable=too-few-public-methods
    """Stands for the configured source backend: only its type is read."""

    source_type = "resana"


def _resana_token_check(monkeypatch, error=None):
    """Make Resana the source and its token check record the user or raise."""
    checked = []

    def ensure_offline_token(manager):
        checked.append(manager.user)
        if error is not None:
            raise error

    monkeypatch.setattr(
        "core.api.views.admin_reporting.SourceManager.get_backend",
        lambda _self: _ResanaSource(),
    )
    monkeypatch.setattr(
        ResanaTokenManager, "ensure_offline_token", ensure_offline_token
    )
    return checked


@pytest.fixture(name="valid_source_token")
def fixture_valid_source_token(monkeypatch):
    """A Resana token the check accepts, so no Keycloak call is made."""
    return _resana_token_check(monkeypatch)


@reporting
@pytest.mark.usefixtures("local_cache")
@pytest.mark.parametrize(
    ("error", "error_name"),
    [
        (ResanaTokenExpired(), "ResanaTokenRequired"),
        (requests.ConnectionError(), "SourceUnavailable"),
    ],
)
def test_synchronize_checks_the_source_token_before_queuing(
    client, monkeypatch, error, error_name
):
    """An unusable source token answers at once and queues nothing."""
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(source_id="12")
    organization.admins.add(user)
    _resana_token_check(monkeypatch, error)
    calls = []
    monkeypatch.setattr(
        "core.api.views.admin_reporting.sync_organization_workspaces.apply_async",
        lambda *_args, **kwargs: calls.append(kwargs),
    )

    response = client.post(SYNCHRONIZE.format(source_id="12"))

    assert response.status_code == 403
    assert response.json()["error_name"] == error_name
    assert not calls
    assert cache.get(organization_sync_lock_key("12")) is None


@reporting
@pytest.mark.usefixtures("local_cache")
def test_synchronize_checks_the_token_of_the_requesting_admin(
    client, monkeypatch, valid_source_token
):
    """The token checked is the one of the admin who asks for the refresh."""
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(source_id="12")
    organization.admins.add(user)
    monkeypatch.setattr(
        "core.api.views.admin_reporting.sync_organization_workspaces.apply_async",
        lambda *_args, **_kwargs: None,
    )

    response = client.post(SYNCHRONIZE.format(source_id="12"))

    assert response.status_code == 202
    assert valid_source_token == [user]


@reporting
@pytest.mark.usefixtures("local_cache")
def test_synchronize_skips_the_resana_check_for_another_source(
    client, monkeypatch, valid_source_token
):
    """Another source has no Resana token to check."""
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(source_id="12")
    organization.admins.add(user)
    monkeypatch.setattr(_ResanaSource, "source_type", "osmose")
    monkeypatch.setattr(
        "core.api.views.admin_reporting.sync_organization_workspaces.apply_async",
        lambda *_args, **_kwargs: None,
    )

    response = client.post(SYNCHRONIZE.format(source_id="12"))

    assert response.status_code == 202
    assert not valid_source_token


@reporting
@pytest.mark.usefixtures("local_cache", "valid_source_token")
def test_synchronize_enqueues_the_workspace_task_once(client, monkeypatch, settings):
    """A second post while the lock is held returns the same task and queues nothing."""
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(source_id="12")
    organization.admins.add(user)
    calls = []

    def fake_apply_async(*_args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(
        "core.api.views.admin_reporting.sync_organization_workspaces.apply_async",
        fake_apply_async,
    )
    settings.ADMIN_ORG_SYNC_TIMEOUT_SECONDS = 120
    first = client.post(SYNCHRONIZE.format(source_id="12"))
    second = client.post(SYNCHRONIZE.format(source_id="12"))

    assert first.status_code == 202
    assert first.json()["timeout_seconds"] == 120
    assert second.json()["timeout_seconds"] == 120
    assert second.status_code == 202
    assert first.json()["task_id"] == second.json()["task_id"]
    assert len(calls) == 1
    assert calls[0]["args"] == [str(user.id), "12"]
    assert calls[0]["task_id"] == first.json()["task_id"]


@reporting
@pytest.mark.usefixtures("local_cache", "valid_source_token")
def test_synchronize_frees_the_lock_when_the_task_cannot_be_queued(client, monkeypatch):
    """A broker error does not leave the organization locked."""
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(source_id="12")
    organization.admins.add(user)

    def broker_down(*_args, **_kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(
        "core.api.views.admin_reporting.sync_organization_workspaces.apply_async",
        broker_down,
    )
    client.raise_request_exception = False
    client.post(SYNCHRONIZE.format(source_id="12"))

    assert cache.get(organization_sync_lock_key("12")) is None


@pytest.mark.usefixtures("local_cache")
def test_sync_task_frees_the_lock_when_the_sync_fails(monkeypatch):
    """A failed refresh drops the lock, so the admin can retry at once."""
    user = factories.UserFactory()
    task_id, created = claim_organization_sync("12")
    assert created and task_id

    def unreachable(*_args, **_kwargs):
        raise requests.ConnectionError()

    monkeypatch.setattr(
        "core.processing.tasks.SourceManager.sync_organization_workspaces",
        unreachable,
    )
    with pytest.raises(requests.ConnectionError):
        sync_organization_workspaces(str(user.id), "12")

    assert cache.get(organization_sync_lock_key("12")) is None


SYNCHRONIZE_STATUS = SYNCHRONIZE + "/{task_id}"


@reporting
@pytest.mark.usefixtures("local_cache")
@pytest.mark.parametrize(
    ("task_status", "state"),
    [
        (None, "pending"),
        ("PENDING", "pending"),
        ("STARTED", "pending"),
        ("SUCCESS", "success"),
        ("FAILURE", "failure"),
        ("REVOKED", "failure"),
    ],
)
def test_synchronize_status_reports_the_task_state(client, task_status, state):
    """The state of a queued refresh is read from its TaskResult."""
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(source_id="12")
    organization.admins.add(user)
    task_id, _ = claim_organization_sync("12")
    if task_status:
        TaskResult.objects.create(task_id=task_id, status=task_status)

    response = client.get(SYNCHRONIZE_STATUS.format(source_id="12", task_id=task_id))

    assert response.status_code == 200
    assert response.json() == {"state": state}


@reporting
@pytest.mark.usefixtures("local_cache")
def test_synchronize_status_refuses_a_task_of_another_organization(client):
    """A task id of an organization the user does not administer is refused."""
    user = factories.UserFactory()
    client.force_login(user)
    mine = factories.OrganizationFactory(source_id="12")
    mine.admins.add(user)
    factories.OrganizationFactory(source_id="13")
    foreign_task, _ = claim_organization_sync("13")
    TaskResult.objects.create(task_id=foreign_task, status="FAILURE")

    other = client.get(SYNCHRONIZE_STATUS.format(source_id="12", task_id=foreign_task))
    foreign = client.get(
        SYNCHRONIZE_STATUS.format(source_id="13", task_id=foreign_task)
    )
    unknown = client.get(SYNCHRONIZE_STATUS.format(source_id="12", task_id="nope"))

    for response in (other, foreign, unknown):
        assert response.status_code == 403
        assert response.json()["error_name"] == "NotOrganizationAdmin"


@pytest.mark.usefixtures("disable_admin_reporting")
def test_synchronize_status_flag_off(client):
    """An inactive flag refuses the status route."""
    user = factories.UserFactory()
    client.force_login(user)
    response = client.get(SYNCHRONIZE_STATUS.format(source_id="12", task_id="t"))
    assert response.status_code == 403
    assert response.json()["error_name"] == "FeatureNotEnabled"


def test_organizations_synchronize_anonymous(client):
    """Anonymous users are refused before the flag is considered."""
    response = client.post(ORGANIZATIONS_SYNCHRONIZE)
    assert response.status_code == 401


@pytest.mark.usefixtures("disable_admin_reporting")
def test_organizations_synchronize_flag_off(client):
    """An inactive flag refuses the membership refresh."""
    client.force_login(factories.UserFactory())
    response = client.post(ORGANIZATIONS_SYNCHRONIZE)
    assert response.status_code == 403
    assert response.json()["error_name"] == "FeatureNotEnabled"


@reporting
def test_organizations_synchronize_returns_an_empty_list(client, monkeypatch):
    """A user who administers nothing gets 200 and an empty list."""
    user = factories.UserFactory()
    client.force_login(user)
    calls = []

    def fake_sync(_self, synced_user):
        calls.append(synced_user.pk)

    monkeypatch.setattr(
        "core.api.views.admin_reporting.SourceManager.sync_administered_organizations",
        fake_sync,
    )
    response = client.post(ORGANIZATIONS_SYNCHRONIZE)

    assert response.status_code == 200
    assert response.json() == []
    assert calls == [user.pk]


@reporting
def test_organizations_synchronize_refreshes_links(client, monkeypatch):
    """The post replaces admin links and returns them ordered by name."""
    user = factories.UserFactory()
    client.force_login(user)
    stale = factories.OrganizationFactory(source_id="gone", name="Gone")
    stale.admins.add(user)
    kept = factories.OrganizationFactory(source_id="org-b", name="Beta")
    earlier = factories.OrganizationFactory(source_id="org-a", name="Alpha")

    def fake_sync(_self, synced_user):
        stale.admins.remove(synced_user)
        kept.admins.add(synced_user)
        earlier.admins.add(synced_user)

    monkeypatch.setattr(
        "core.api.views.admin_reporting.SourceManager.sync_administered_organizations",
        fake_sync,
    )
    response = client.post(ORGANIZATIONS_SYNCHRONIZE)

    assert response.status_code == 200
    assert response.json() == [
        {"id": "org-a", "name": "Alpha", "last_sync": None},
        {"id": "org-b", "name": "Beta", "last_sync": None},
    ]
    assert user not in stale.admins.all()


@reporting
def test_organizations_synchronize_reports_an_expired_resana_token(client, monkeypatch):
    """An expired source token is ResanaTokenRequired."""
    client.force_login(factories.UserFactory())

    def expired(*_args, **_kwargs):
        raise ResanaTokenExpired()

    monkeypatch.setattr(
        "core.api.views.admin_reporting.SourceManager.sync_administered_organizations",
        expired,
    )
    response = client.post(ORGANIZATIONS_SYNCHRONIZE)
    assert response.status_code == 403
    assert response.json()["error_name"] == "ResanaTokenRequired"


@reporting
def test_organizations_synchronize_reports_an_unreachable_source(client, monkeypatch):
    """A source that cannot be reached is SourceUnavailable."""
    client.force_login(factories.UserFactory())

    def unreachable(*_args, **_kwargs):
        raise requests.ConnectionError()

    monkeypatch.setattr(
        "core.api.views.admin_reporting.SourceManager.sync_administered_organizations",
        unreachable,
    )
    response = client.post(ORGANIZATIONS_SYNCHRONIZE)
    assert response.status_code == 403
    assert response.json()["error_name"] == "SourceUnavailable"


@reporting
def test_managers_lists_members_and_marks_connected_ones(client, managers_url):
    """Connected managers come first and include last_login."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    workspace = factories.WorkspaceFactory(
        organization=org,
        members=[
            {
                "name": "Roux",
                "firstName": "Paul",
                "email": "paul.roux@dgad.gouv.fr",
            },
            {
                "name": "Martin",
                "firstName": "Claire",
                "email": "claire.martin@dgad.gouv.fr",
            },
        ],
    )
    login_time = timezone.now()
    manager = factories.UserFactory(
        email="claire.martin@dgad.gouv.fr", last_login=login_time
    )
    manager.workspaces.add(workspace)

    response = client.get(managers_url(workspace))

    assert response.status_code == 200
    body = response.json()
    assert body["connected_count"] == 1
    assert body["managers_count"] == 2
    assert body["results"][0]["connected"] is True
    assert body["results"][0]["email"] == "claire.martin@dgad.gouv.fr"
    assert body["results"][0]["last_login"] is not None
    assert body["results"][1]["connected"] is False
    assert body["results"][1]["last_login"] is None


@reporting
def test_managers_counts_a_repeated_email_once_like_the_list(client, managers_url):
    """The modal's connected_count matches the list for a repeated email."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    member = {"name": "Martin", "firstName": "Claire", "email": "claire@dgad.gouv.fr"}
    workspace = factories.WorkspaceFactory(
        organization=org,
        members=[member, {**member, "email": "Claire@dgad.gouv.fr"}],
    )
    factories.UserFactory(email="claire@dgad.gouv.fr").workspaces.add(workspace)

    modal = client.get(managers_url(workspace)).json()
    row = client.get(WORKSPACES, {"organization": org.source_id}).json()["results"][0]

    assert modal["connected_count"] == 1
    assert row["connected_count"] == 1


@reporting
def test_managers_rejects_a_foreign_workspace(client, managers_url):
    """A workspace from another organization is hidden from this admin."""
    user = factories.UserFactory()
    client.force_login(user)
    org = factories.OrganizationFactory()
    org.admins.add(user)
    foreign = factories.OrganizationFactory()
    workspace = factories.WorkspaceFactory(organization=foreign)

    response = client.get(managers_url(workspace))

    assert response.status_code == 403
    assert response.json()["error_name"] == "NotOrganizationAdmin"


def test_managers_anonymous(client, managers_url):
    """Anonymous users cannot open the managers modal."""
    workspace = factories.WorkspaceFactory()
    response = client.get(managers_url(workspace))
    assert response.status_code == 401


STATS = "/api/v1.0/admin/stats"


@reporting
def test_stats_count_the_whole_organization(client):
    """Tiles count every workspace, and both destinations of a double success."""
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(
        source_id="org", last_sync=timezone.now()
    )
    organization.admins.add(user)
    factories.WorkspaceFactory(organization=organization, title="Fresh")
    failed = factories.WorkspaceFactory(organization=organization, title="Failed")
    factories.MigrationRunFactory(
        workspace=failed,
        destination="drive",
        status=MigrationRun.Status.FAILURE,
    )
    both = factories.WorkspaceFactory(organization=organization, title="Both")
    factories.MigrationRunFactory(
        workspace=both,
        destination="drive",
        status=MigrationRun.Status.SUCCESS,
    )
    factories.MigrationRunFactory(
        workspace=both,
        destination="archive",
        status=MigrationRun.Status.SUCCESS,
    )
    pending = factories.WorkspaceFactory(organization=organization, title="Running")
    factories.MigrationRunFactory(
        workspace=pending,
        destination="drive",
        status=MigrationRun.Status.PENDING,
    )
    factories.WorkspaceFactory(title="Elsewhere")

    response = client.get(STATS, {"organization": "org"})

    assert response.status_code == 200
    body = response.json()
    assert body["last_sync"] is not None
    assert body["resana"] == 4
    assert body["not_migrated"] == 2
    assert body["failure"] == 1
    assert body["pending"] == 1
    assert body["drive"] == 1
    assert body["archive"] == 1
    assert body["locked"] == 0
    assert body["connected"] == 0


@reporting
def test_stats_count_locked_workspaces(client):
    """The locked tile counts workspaces shown as LOCKED.

    A finished migration that is still frozen stays out of that tile and out
    of not_migrated. An unmigrated frozen workspace is locked, not not-migrated.
    """
    user = factories.UserFactory()
    client.force_login(user)
    organization = factories.OrganizationFactory(source_id="org")
    organization.admins.add(user)
    factories.WorkspaceFactory(organization=organization)
    factories.WorkspaceFactory(organization=organization, is_source_locked=True)
    done = factories.WorkspaceFactory(
        organization=organization, title="Done", is_source_locked=True
    )
    factories.MigrationRunFactory(
        workspace=done,
        destination="drive",
        status=MigrationRun.Status.SUCCESS,
    )

    body = client.get(STATS, {"organization": "org"}).json()

    assert body["resana"] == 3
    assert body["locked"] == 1
    assert body["not_migrated"] == 1


def test_stats_use_one_query(django_assert_num_queries):
    """The tile counts share a single aggregate."""
    organization = factories.OrganizationFactory()
    factories.WorkspaceFactory(organization=organization)
    with django_assert_num_queries(1):
        stats = organization_stats(organization)
    assert stats["resana"] == 1
    assert stats["locked"] == 0


def test_stats_anonymous(client):
    """Anonymous users cannot read organization stats."""
    response = client.get(STATS, {"organization": "org"})
    assert response.status_code == 401


def test_admin_sql_counts_search_and_file_counts(extra_task, django_assert_num_queries):
    """RawSQL members, search and file counts match the JSON stored on workspaces."""
    organization = factories.OrganizationFactory()
    linked = factories.WorkspaceFactory(
        organization=organization,
        title="Lié",
        members=[
            {
                "name": "Martin",
                "firstName": "Claire",
                "email": "claire@example.com",
            },
            {
                "name": "Martin",
                "firstName": "Claire",
                "email": "claire@example.com",
            },
            {"name": "Roux", "firstName": "Paul", "email": ""},
            {"name": "Sans", "firstName": "Mail"},
        ],
    )
    manager = factories.UserFactory(email="claire@example.com")
    manager.workspaces.add(linked)
    broken = factories.WorkspaceFactory(
        organization=organization,
        title="Cassé",
        members={"not": "an array"},
    )
    extra_task(
        broken,
        "counts-1",
        report={"summary": {"source_files_count": "12"}, "files": []},
    )
    factories.WorkspaceFactory(
        organization=organization,
        title="Comité été",
        members=[],
    )
    factories.WorkspaceFactory(
        organization=organization,
        title="Gelé",
        is_source_locked=True,
        members=[],
    )

    with django_assert_num_queries(4):
        rows = {
            row.title: row
            for row in annotate_admin_workspaces(
                Workspace.objects.filter(organization=organization)
            )
        }
        assert rows["Lié"].managers_count == 4
        assert rows["Lié"].connected_count == 1
        assert rows["Cassé"].managers_count == 0
        assert rows["Cassé"].connected_count == 0
        assert rows["Cassé"].source_files_count == 12
        assert rows["Comité été"].source_files_count is None

        stats = organization_stats(organization)
        assert stats["connected"] == 1
        assert stats["locked"] == 1

        by_title = list(
            admin_workspaces(organization, validate_list_params({"search": "ete"}))
        )
        by_name = list(
            admin_workspaces(
                organization, validate_list_params({"search": "Claire Martin"})
            )
        )

    assert [workspace.title for workspace in by_title] == ["Comité été"]
    assert [workspace.title for workspace in by_name] == ["Lié"]


@reporting
def test_organizations_synchronize_reports_a_portal_refusal(client, monkeypatch):
    """An error object returned with HTTP 200 is SourceUnavailable, not a 500."""
    client.force_login(factories.UserFactory())

    def refused(*_args, **_kwargs):
        raise ResanaPortalError("Accès refusé")

    monkeypatch.setattr(
        "core.api.views.admin_reporting.SourceManager.sync_administered_organizations",
        refused,
    )
    response = client.post(ORGANIZATIONS_SYNCHRONIZE)
    assert response.status_code == 403
    assert response.json()["error_name"] == "SourceUnavailable"


def test_sync_task_goes_to_the_admin_sync_queue():
    """The refresh is routed to the queue of the dedicated worker."""
    route = app.amqp.router.route({}, sync_organization_workspaces.name)

    assert route["queue"].name == "admin-sync"
