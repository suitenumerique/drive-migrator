"""Tests for the core admin: UserAdmin actions, Workspace and ExtraTaskInfo pages."""

import csv
import io
from traceback import format_exc

from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest
from django_celery_results.models import TaskResult
from structlog.testing import capture_logs

from core.admin import TaskResultListAdmin, UserAdmin, WorkspaceAdmin
from core.factories import (
    MigrationRunFactory,
    TokenFactory,
    UserFactory,
    WorkspaceFactory,
    latest_token,
)
from core.models import (
    ExtraTaskInfo,
    MigrationRun,
    ResanaEmailMapping,
    User,
    Workspace,
)
from core.services.migration_runs import start_migration_run

pytestmark = pytest.mark.django_db


def _admin_request():
    """Build a fake admin POST request with a working messages framework."""
    request = RequestFactory().post("/admin/core/user/")
    request.session = {}
    request._messages = FallbackStorage(request)  # pylint: disable=protected-access
    return request


def _connected_user():
    return UserFactory(
        resana_access_token="resana-access",
        resana_refresh_token="resana-refresh",
        resana_session_id="session-id",
        resana_csrf_token="csrf-token",
        resana_token_expires_at=timezone.now(),
        oidc_access_token="drive-access",
        oidc_refresh_token="drive-refresh",
        oidc_token_expires_at=timezone.now(),
    )


def test_reset_resana_connection_clears_resana_tokens_only():
    """reset_resana_connection clears Resana tokens and leaves Drive tokens untouched."""
    user = _connected_user()
    previous_updated_at = latest_token(user, "resana").updated_at
    user_admin = UserAdmin(User, admin.site)

    user_admin.reset_resana_connection(
        _admin_request(), User.objects.filter(pk=user.pk)
    )

    user.refresh_from_db()
    assert latest_token(user, "resana").access_token == ""
    assert latest_token(user, "resana").refresh_token == ""
    assert latest_token(user, "resana").extra_info.get("resana_session_id", "") == ""
    assert latest_token(user, "resana").extra_info.get("resana_csrf_token", "") == ""
    assert latest_token(user, "resana").expires_at is None
    assert latest_token(user, "drive").access_token == "drive-access"
    assert latest_token(user, "drive").refresh_token == "drive-refresh"
    assert latest_token(user, "drive").expires_at is not None
    assert latest_token(user, "resana").updated_at > previous_updated_at


def test_reset_drive_connection_clears_drive_tokens_only():
    """reset_drive_connection clears Drive tokens and leaves Resana tokens untouched."""
    user = _connected_user()
    previous_updated_at = latest_token(user, "drive").updated_at
    user_admin = UserAdmin(User, admin.site)

    user_admin.reset_drive_connection(_admin_request(), User.objects.filter(pk=user.pk))

    user.refresh_from_db()
    assert latest_token(user, "drive").access_token == ""
    assert latest_token(user, "drive").refresh_token == ""
    assert latest_token(user, "drive").expires_at is None
    assert latest_token(user, "resana").access_token == "resana-access"
    assert latest_token(user, "resana").refresh_token == "resana-refresh"
    assert latest_token(user, "resana").expires_at is not None
    assert latest_token(user, "drive").updated_at > previous_updated_at


def test_reset_resana_connection_clears_every_login_of_the_user():
    """A run may still use an older login: its secrets go too, its row stays."""
    user = _connected_user()
    older = latest_token(user, "resana")
    TokenFactory(user=user, backend="resana")
    user_admin = UserAdmin(User, admin.site)

    user_admin.reset_resana_connection(
        _admin_request(), User.objects.filter(pk=user.pk)
    )

    older.refresh_from_db()
    assert older.access_token == ""
    assert latest_token(user, "resana").access_token == ""
    assert user.tokens.filter(backend="resana").count() == 2


def test_reset_resana_connection_applies_to_every_selected_user():
    """The action iterates over the whole queryset, not just the first user."""
    users = [_connected_user(), _connected_user()]
    user_admin = UserAdmin(User, admin.site)

    user_admin.reset_resana_connection(
        _admin_request(), User.objects.filter(pk__in=[u.pk for u in users])
    )

    for user in users:
        user.refresh_from_db()
        assert latest_token(user, "resana").access_token == ""


def _restore(*workspaces, confirmed=True):
    """Run the restore action on workspaces, through the admin, confirmed or not."""
    data = {"action": "restore", "_selected_action": [w.pk for w in workspaces]}
    if confirmed:
        data["post"] = "yes"
    with capture_logs() as logs:
        response = _admin_client().post("/admin/core/workspace/", data)
    return response, logs


def test_restore_asks_first_and_changes_nothing():
    """Nothing in the admin undoes a restore: a confirmation page lists the
    workspaces first."""
    run = MigrationRunFactory(status="SUCCESS", workspace__title="Équipe")

    response, _ = _restore(run.workspace, confirmed=False)

    assert response.status_code == 200
    assert "Yes, restore" in response.content.decode()
    assert "Équipe" in response.content.decode()
    run.refresh_from_db()
    assert run.status == MigrationRun.Status.SUCCESS


def test_restore_lets_a_finished_workspace_be_migrated_anew():
    """Its finished runs are cleared, kept as history: the workspace counts as
    never migrated, and a new migration starts from scratch."""
    workspace = WorkspaceFactory()
    succeeded = MigrationRunFactory(workspace=workspace, status="SUCCESS")
    failed = MigrationRunFactory(workspace=workspace, status="FAILURE")

    response, logs = _restore(workspace)

    assert response.status_code == 302
    for run in (succeeded, failed):
        run.refresh_from_db()
        assert run.status == MigrationRun.Status.CLEARED
    assert workspace.current_migration_run() is None
    relaunched = start_migration_run(workspace, "archive", UserFactory())
    assert relaunched.status == MigrationRun.Status.PENDING
    restored = next(log for log in logs if log["event"] == "workspaces_restored")
    assert restored["workspace_ids"] == [str(workspace.id)]
    assert restored["runs_cleared"] == 2


@pytest.mark.parametrize("status", ["PENDING", "PROCESSING"])
def test_restore_leaves_a_workspace_with_a_migration_in_progress(status):
    """Its export is still running: neither its run nor its history change,
    while the other workspaces selected are restored."""
    busy = WorkspaceFactory()
    history = MigrationRunFactory(workspace=busy, status="FAILURE")
    running = MigrationRunFactory(workspace=busy, status=status)
    other = MigrationRunFactory(status="FAILURE")

    _, logs = _restore(busy, other.workspace)

    history.refresh_from_db()
    running.refresh_from_db()
    other.refresh_from_db()
    assert (history.status, running.status) == ("FAILURE", status)
    assert other.status == MigrationRun.Status.CLEARED
    restored = next(log for log in logs if log["event"] == "workspaces_restored")
    assert restored["skipped_in_progress"] == [str(busy.id)]


def test_workspace_page_has_a_restore_button_that_asks_first():
    """The button on a workspace page runs the restore action on it, which
    asks for confirmation first."""
    run = MigrationRunFactory(status="SUCCESS", workspace__title="Équipe")
    client = _admin_client()

    page = client.get(f"/admin/core/workspace/{run.workspace.id}/change/")
    response = client.post(
        "/admin/core/workspace/",
        {"action": "restore", "_selected_action": run.workspace.pk},
    )

    content = page.content.decode()
    assert 'value="restore"' in content
    assert f'name="_selected_action" value="{run.workspace.pk}"' in content
    assert "Yes, restore" in response.content.decode()
    run.refresh_from_db()
    assert run.status == MigrationRun.Status.SUCCESS


def test_workspace_changelist_renders_with_a_run():
    """The Workspace changelist must render without crashing on User field lookups."""
    admin_user = UserFactory(is_staff=True, is_superuser=True)
    MigrationRunFactory(user=UserFactory())
    client = Client()
    client.force_login(admin_user)

    response = client.get("/admin/core/workspace/")

    assert response.status_code == 200


def test_workspace_changelist_loads_run_users_in_constant_queries(
    django_assert_max_num_queries,
):
    """The run users shown in the changelist come with the prefetched runs."""
    for _ in range(5):
        MigrationRunFactory(user=UserFactory())
    client = Client()
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    client.get("/admin/core/workspace/")
    with django_assert_max_num_queries(12) as captured:
        response = client.get("/admin/core/workspace/")
    baseline = len(captured)
    for _ in range(5):
        MigrationRunFactory(user=UserFactory())

    with django_assert_max_num_queries(baseline):
        response = client.get("/admin/core/workspace/")

    assert response.status_code == 200


@pytest.mark.parametrize(
    "status, expected",
    [
        ("FAILURE", ["failed"]),
        ("SUCCESS", ["cleared_then_migrated"]),
        ("PENDING", ["processing"]),
        ("NONE", ["never_launched"]),
    ],
)
def test_workspace_status_filter_follows_the_status_shown(status, expected):
    """The admin status filter matches the status of the run the Status column
    shows, not the cleared or older runs of the workspace."""
    MigrationRunFactory(workspace=WorkspaceFactory(title="failed"), status="FAILURE")
    cleared_then_migrated = WorkspaceFactory(title="cleared_then_migrated")
    MigrationRunFactory(workspace=cleared_then_migrated, status="CLEARED")
    MigrationRunFactory(workspace=cleared_then_migrated, status="SUCCESS")
    MigrationRunFactory(
        workspace=WorkspaceFactory(title="processing"), status="PROCESSING"
    )
    WorkspaceFactory(title="never_launched")
    client = Client()
    client.force_login(UserFactory(is_staff=True, is_superuser=True))

    response = client.get("/admin/core/workspace/", {"run_status": status})

    assert response.status_code == 200
    shown = sorted(workspace.title for workspace in response.context["cl"].result_list)
    assert shown == expected


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        # Status column: FAILURE, NONE (no run), SUCCESS.
        ("6", ["failed", "never_launched", "migrated"]),
        # User email column of the run shown.
        ("8", ["migrated", "failed", "never_launched"]),
    ],
)
def test_workspace_changelist_sorts_on_the_run_shown(column, expected):
    """The Status and User email columns sort on the run they show."""
    MigrationRunFactory(
        workspace=WorkspaceFactory(title="failed"),
        status="FAILURE",
        user=UserFactory(email="b@example.com"),
    )
    MigrationRunFactory(
        workspace=WorkspaceFactory(title="migrated"),
        status="SUCCESS",
        user=UserFactory(email="a@example.com"),
    )
    WorkspaceFactory(title="never_launched")

    response = _admin_client().get("/admin/core/workspace/", {"o": column})

    assert response.status_code == 200
    shown = [workspace.title for workspace in response.context["cl"].result_list]
    assert shown == expected


def test_workspace_search_on_email_finds_the_user_of_the_run_shown():
    """The search on a user email matches the run the User email column shows,
    not a cleared run of another user."""
    shown = MigrationRunFactory(user=UserFactory(email="shown@example.com"))
    MigrationRunFactory(
        workspace=WorkspaceFactory(title="cleared"),
        user=UserFactory(email="gone@example.com"),
        status="CLEARED",
    )
    client = Client()
    client.force_login(UserFactory(is_staff=True, is_superuser=True))

    found = {
        email: [
            workspace.id
            for workspace in client.get("/admin/core/workspace/", {"q": email})
            .context["cl"]
            .result_list
        ]
        for email in ("shown@example.com", "gone@example.com")
    }

    assert found == {"shown@example.com": [shown.workspace_id], "gone@example.com": []}


def _admin_client():
    client = Client()
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    return client


def _extra_task(workspace, user=None, task_id="task-1"):
    return ExtraTaskInfo.objects.create(
        task_result=TaskResult.objects.create(task_id=task_id),
        workspace=workspace,
        user=user,
    )


def test_workspace_changelist_searches_by_linked_user_email():
    """A workspace is found by the email of a linked user, without migration user."""
    found = WorkspaceFactory(title="Found", migration_user=None)
    UserFactory(email="alice@example.com").workspaces.add(found)
    other = WorkspaceFactory(title="Other", migration_user=None)
    UserFactory(email="bob@example.com").workspaces.add(other)

    response = _admin_client().get("/admin/core/workspace/", {"q": "alice@example.com"})

    assert list(response.context["cl"].queryset) == [found]


def test_extra_task_changelist_escapes_workspace_title():
    """A workspace title is user data: it is rendered escaped inside its link."""
    workspace = WorkspaceFactory(title="<b>evil</b>")
    _extra_task(workspace, user=UserFactory())

    response = _admin_client().get("/admin/core/extrataskinfo/")

    content = response.content.decode()
    assert f'href="/admin/core/workspace/{workspace.id}/change/"' in content
    assert "&lt;b&gt;evil&lt;/b&gt;" in content
    assert "<b>evil</b>" not in content


def test_extra_task_changelist_links_user_or_shows_empty_value():
    """The user column links to the user, or shows the empty value otherwise."""
    user = UserFactory()
    _extra_task(WorkspaceFactory(), user=user, task_id="task-1")
    _extra_task(WorkspaceFactory(), user=None, task_id="task-2")

    response = _admin_client().get("/admin/core/extrataskinfo/")

    content = response.content.decode()
    assert f'<a href="/admin/core/user/{user.id}/change/">{user.email}</a>' in content
    assert '<td class="field-get_user">-</td>' in content


def test_workspace_inline_links_task_result():
    """The run inline on the workspace page links to its Celery task result."""
    workspace = WorkspaceFactory()
    extra_task = _extra_task(workspace, user=UserFactory())
    task_result_id = extra_task.task_result.id

    response = _admin_client().get(f"/admin/core/workspace/{workspace.id}/change/")

    assert (
        f'<a href="/admin/django_celery_results/taskresult/{task_result_id}/change/">'
        f"{task_result_id}</a>"
    ) in response.content.decode()


def _count_queries(client, url):
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url)
    assert response.status_code == 200
    return len(queries)


def test_migration_run_changelist_shows_runs_and_searches_by_user_email():
    """The runs changelist renders its columns and finds a run by its starter."""
    run = MigrationRunFactory(status="FAILURE")
    other = MigrationRunFactory(status="SUCCESS")
    client = _admin_client()

    content = client.get("/admin/core/migrationrun/").content.decode()
    assert f'<td class="field-user nowrap">{run.user.email}</td>' in content
    assert '<td class="field-status">Failure</td>' in content

    found = client.get(
        "/admin/core/migrationrun/", {"q": run.user.email}
    ).content.decode()
    assert str(run.id) in found
    assert str(other.id) not in found


def test_migration_run_changelist_queries_do_not_grow_with_runs():
    """list_select_related loads workspace and user for the whole page."""
    client = _admin_client()
    MigrationRunFactory()
    one_run = _count_queries(client, "/admin/core/migrationrun/")
    for _ in range(3):
        MigrationRunFactory()

    assert _count_queries(client, "/admin/core/migrationrun/") == one_run


def test_migration_run_change_page_renders():
    run = MigrationRunFactory()

    response = _admin_client().get(f"/admin/core/migrationrun/{run.id}/change/")

    assert response.status_code == 200


def test_workspace_page_lists_its_migration_runs():
    """The runs inline shows each run of the workspace, read-only, and the
    task inline shows the run of each task."""
    workspace = WorkspaceFactory()
    run = MigrationRunFactory(workspace=workspace, status="FAILURE")
    extra_task = _extra_task(workspace, user=run.user)
    extra_task.migration_run = run
    extra_task.save()

    response = _admin_client().get(f"/admin/core/workspace/{workspace.id}/change/")

    content = response.content.decode()
    assert response.status_code == 200
    runs_inline = content.split('id="migration_runs-group"')[1].split("</fieldset>")[0]
    assert "Failure" in runs_inline
    assert run.user.email in runs_inline
    # Read-only: no form field to edit a run from the workspace.
    assert 'name="migration_runs-0-status"' not in content
    # The task inline names its run.
    assert str(run) in content


def test_workspace_page_queries_do_not_grow_with_runs():
    """The runs inline loads the user of every run in the same query."""
    workspace = WorkspaceFactory()
    MigrationRunFactory(workspace=workspace, status="FAILURE")
    client = _admin_client()
    url = f"/admin/core/workspace/{workspace.id}/change/"
    # Fills the content types cache, empty when the test runs first in its
    # process (alone, or in a parallel worker): not counted in one_run.
    _count_queries(client, url)
    one_run = _count_queries(client, url)
    for _ in range(3):
        MigrationRunFactory(workspace=workspace, status="FAILURE")

    assert _count_queries(client, url) == one_run


def test_taskresult_changelist_shows_workspace_and_user():
    """The TaskResult changelist links the migrated workspace and its user."""
    user = UserFactory()
    workspace = WorkspaceFactory(title="Migrated")
    _extra_task(workspace, user=user, task_id="task-1")
    _extra_task(WorkspaceFactory(), user=None, task_id="task-2")

    response = _admin_client().get("/admin/django_celery_results/taskresult/")

    content = response.content.decode()
    assert (
        f'<a href="/admin/core/workspace/{workspace.id}/change/">Migrated</a>'
        in content
    )
    assert f'<a href="/admin/core/user/{user.id}/change/">{user.email}</a>' in content
    assert '<td class="field-get_user">-</td>' in content


def test_taskresult_changelist_shows_empty_cells_without_extra_task_info():
    """A TaskResult without ExtraTaskInfo renders the empty value in both cells."""
    TaskResult.objects.create(task_id="orphan")

    response = _admin_client().get("/admin/django_celery_results/taskresult/")

    content = response.content.decode()
    assert response.status_code == 200
    assert '<td class="field-get_workspace">-</td>' in content
    assert '<td class="field-get_user">-</td>' in content


def test_taskresult_changelist_hides_task_name_columns():
    """The task names are left out of the changelist; other columns are kept."""
    TaskResult.objects.create(task_id="task-1")

    response = _admin_client().get("/admin/django_celery_results/taskresult/")

    content = response.content.decode()
    assert "field-task_id" in content
    assert "field-task_name" not in content
    assert "field-periodic_task_name" not in content


def _raise_chained_error():
    try:
        raise KeyError("first")
    except KeyError as error:
        raise ValueError("Failed\nDetails: several\nlines") from error


def test_taskresult_changelist_shows_raised_error_name():
    """The error column names the raised exception, not its cause or message."""
    try:
        _raise_chained_error()
    except ValueError:
        TaskResult.objects.create(task_id="task-1", traceback=format_exc())

    response = _admin_client().get("/admin/django_celery_results/taskresult/")

    assert '<td class="field-get_error">ValueError</td>' in response.content.decode()


@pytest.mark.parametrize(
    ("traceback", "expected"),
    [
        (None, "-"),
        ("", "-"),
        ("not a traceback", "-"),
        (
            "Traceback (most recent call last):\n"
            '  File "session.py", line 493, in send\n'
            "    raise EndpointConnectionError()\n"
            'botocore.exceptions.EndpointConnectionError: Could not connect: "http://x"\n',
            "EndpointConnectionError",
        ),
        (
            "Traceback (most recent call last):\n"
            '  File "task.py", line 1, in run\n'
            "    raise KeyboardInterrupt\n"
            "KeyboardInterrupt\n",
            "KeyboardInterrupt",
        ),
    ],
)
def test_taskresult_get_error(traceback, expected):
    """The error name has no module path; without traceback it is the empty value."""
    model_admin = TaskResultListAdmin(TaskResult, admin.site)

    assert model_admin.get_error(TaskResult(traceback=traceback)) == expected


def test_taskresult_changelist_escapes_workspace_title():
    """A workspace title is user data: it is rendered escaped inside its link."""
    workspace = WorkspaceFactory(title="<b>evil</b>")
    _extra_task(workspace, user=UserFactory())

    response = _admin_client().get("/admin/django_celery_results/taskresult/")

    content = response.content.decode()
    assert "&lt;b&gt;evil&lt;/b&gt;" in content
    assert "<b>evil</b>" not in content


def test_taskresult_changelist_loads_related_in_a_single_query(
    django_assert_num_queries,
):
    """select_related loads workspace and user for the whole changelist."""
    for index in range(3):
        _extra_task(WorkspaceFactory(), user=UserFactory(), task_id=f"t-{index}")
    TaskResult.objects.create(task_id="orphan")
    client = _admin_client()

    with django_assert_num_queries(9):
        response = client.get("/admin/django_celery_results/taskresult/")

    assert response.status_code == 200


def test_workspace_export_as_csv_writes_one_line_per_workspace():
    """export_as_csv lists user, domain, title, Resana organization, last run date,
    destination statuses and Drive root id, and tolerates a workspace without
    migration user."""
    ResanaEmailMapping.objects.create(
        domain="example.com",
        resana_organization_name="Org",
        resana_organization_uuid="org-uuid",
    )
    user = UserFactory(email="alice@example.com")
    migrated = WorkspaceFactory(title="Migrated")
    for destination, status in [
        ("archive", "SUCCESS"),
        ("resana", "FAILURE"),
        ("drive", "SUCCESS"),
    ]:
        MigrationRunFactory(
            workspace=migrated,
            user=user,
            destination=destination,
            status=status,
            destination_metadata=(
                {"workspace_id": "drive-root-id"} if destination == "drive" else {}
            ),
        )
    # TaskResult.date_done is set automatically on save.
    date_done = _extra_task(migrated, user=user).task_result.date_done
    orphan = WorkspaceFactory(title="Orphan")
    model_admin = WorkspaceAdmin(Workspace, admin.site)

    response = model_admin.export_as_csv(
        RequestFactory().get("/"),
        Workspace.objects.filter(pk__in=[migrated.pk, orphan.pk]).order_by("title"),
    )

    assert response["Content-Disposition"] == "attachment; filename=core.workspace.csv"
    rows = list(csv.reader(io.StringIO(response.content.decode())))
    assert rows == [
        [
            "user",
            "domain",
            "titre",
            "destination",
            "date",
            "archive",
            "resana",
            "drive",
            "drive_id",
        ],
        [
            "alice@example.com",
            "example.com",
            "Migrated",
            "Org",
            str(date_done),
            "SUCCESS",
            "FAILURE",
            "SUCCESS",
            "drive-root-id",
        ],
        ["", "", "Orphan", "", "", "NONE", "NONE", "NONE", ""],
    ]


def _export_csv(workspaces):
    """export_as_csv on the queryset the admin gives it: that of get_queryset."""
    request = RequestFactory().get("/")
    model_admin = WorkspaceAdmin(Workspace, admin.site)
    queryset = model_admin.get_queryset(request).filter(
        pk__in=[workspace.pk for workspace in workspaces]
    )
    response = model_admin.export_as_csv(request, queryset)
    return list(csv.reader(io.StringIO(response.content.decode())))[1:]


def test_workspace_export_as_csv_leaves_out_the_date_of_a_cleared_run():
    """The date is that of the latest run not cleared, as the status columns."""
    workspace = WorkspaceFactory()
    date_done = _extra_task(workspace, task_id="shown").task_result.date_done
    cleared = _extra_task(workspace, task_id="cleared")
    cleared.migration_run = MigrationRunFactory(workspace=workspace, status="CLEARED")
    cleared.save()

    assert _export_csv([workspace])[0][4] == str(date_done)


def test_workspace_export_as_csv_reads_in_constant_queries():
    """Exporting more workspaces adds no query."""
    ResanaEmailMapping.objects.create(
        domain="example.com",
        resana_organization_name="Org",
        resana_organization_uuid="org-uuid",
    )
    workspaces = []
    for index in range(4):
        workspace = WorkspaceFactory()
        user = UserFactory(email=f"user-{index}@example.com")
        MigrationRunFactory(workspace=workspace, user=user, destination="drive")
        _extra_task(workspace, user=user, task_id=f"task-{index}")
        workspaces.append(workspace)

    with CaptureQueriesContext(connection) as one:
        _export_csv(workspaces[:1])
    with CaptureQueriesContext(connection) as four:
        rows = _export_csv(workspaces)

    assert len(rows) == 4
    assert len(four.captured_queries) == len(one.captured_queries)


def test_workspace_change_form_leaves_out_the_columns_replaced_by_runs():
    """The run columns of Workspace are not editable: nothing reads them."""
    workspace = WorkspaceFactory()

    response = _admin_client().get(f"/admin/core/workspace/{workspace.pk}/change/")

    assert response.status_code == 200
    fields = response.context["adminform"].form.fields
    assert "title" in fields
    for name in WorkspaceAdmin.exclude:
        assert name not in fields
