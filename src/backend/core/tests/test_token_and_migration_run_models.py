"""Token and MigrationRun models, and the copy of the rows already stored."""

import importlib
from datetime import timedelta

from django.apps import apps
from django.core.exceptions import ValidationError
from django.utils import timezone

import pytest
from django_celery_results.models import TaskResult

from core import factories
from core.models import (
    ExtraTaskInfo,
    MigratedItem,
    MigrationRun,
    Token,
    User,
    Workspace,
    current_run_status,
    prefetch_migration_runs_by_relevance,
)

backfill = importlib.import_module(
    "core.migrations.0037_copy_tokens_and_migration_runs"
)

pytestmark = pytest.mark.django_db


def _task(task_id, status, when):
    task = TaskResult.objects.create(task_id=task_id, status=status)
    TaskResult.objects.filter(pk=task.pk).update(date_created=when)
    task.refresh_from_db()
    return task


def _run(workspace, task, user=None):
    return ExtraTaskInfo.objects.create(
        task_result=task, workspace=workspace, user=user
    )


def _legacy_user(**columns):
    """A user with credentials in the User columns, as before Token."""
    user = factories.UserFactory()
    User.objects.filter(pk=user.pk).update(**columns)
    user.refresh_from_db()
    return user


def test_copy_stores_generic_tokens_and_keeps_user_columns():
    """Existing credentials become Token rows. The user columns stay."""
    expires_at = timezone.now() + timedelta(hours=1)
    user = _legacy_user(
        resana_access_token="enc-access",
        resana_refresh_token="enc-refresh",
        resana_session_id="enc-session",
        resana_csrf_token="enc-csrf",
        resana_token_expires_at=expires_at,
        oidc_access_token="oidc-access",
        oidc_refresh_token="oidc-refresh",
        oidc_token_expires_at=expires_at,
    )
    bare = factories.UserFactory()

    backfill.copy_tokens_and_migrations(apps, None)

    resana = Token.objects.get(user=user, backend="resana")
    assert resana.access_token == "enc-access"
    assert resana.refresh_token == "enc-refresh"
    assert resana.expires_at == expires_at
    assert resana.extra_info == {
        "resana_session_id": "enc-session",
        "resana_csrf_token": "enc-csrf",
    }
    drive = Token.objects.get(user=user, backend="drive")
    assert drive.access_token == "oidc-access"
    assert drive.extra_info == {}
    assert Token.objects.filter(user=bare).count() == 0
    user.refresh_from_db()
    assert user.resana_access_token == "enc-access"
    assert user.oidc_access_token == "oidc-access"


def test_copy_builds_one_run_per_stored_task():
    """The latest task keeps the workspace columns. Earlier ones stay history."""
    earlier = timezone.now() - timedelta(days=2)
    later = timezone.now() - timedelta(days=1)
    user = _legacy_user(
        resana_access_token="enc-access",
        resana_refresh_token="enc-refresh",
        oidc_access_token="oidc-access",
        oidc_refresh_token="oidc-refresh",
    )
    workspace = factories.WorkspaceFactory(
        source_type="resana",
        status=Workspace.Status.SUCCESS,
        destination_statuses={"drive": Workspace.Status.SUCCESS},
        destination_metadata={"drive": {"workspace_id": "root"}},
        is_truncated=True,
        download_errors=[{"id": "1", "name": "a.pdf", "path": "a.pdf", "error": "x"}],
        upload_errors=[{"destination": "drive", "path": "b.pdf", "error": "too_big"}],
        migration_user=user,
    )
    first = _run(workspace, _task("first", "SUCCESS", earlier), user)
    second = _run(workspace, _task("second", "FAILURE", later), user)

    reset = factories.WorkspaceFactory(
        source_type="osmose", status=Workspace.Status.NONE
    )
    reset_task = _run(reset, _task("reset", "SUCCESS", later))

    failed = factories.WorkspaceFactory(
        source_type="filesystem",
        status=Workspace.Status.FAILURE,
        download_errors=[{"id": "2", "name": "c.pdf", "path": "c.pdf", "error": "y"}],
        upload_errors=[{"path": "d.pdf", "error": "too_big"}],
        migration_user=user,
    )
    failed_at = failed.updated_at

    backfill.copy_tokens_and_migrations(apps, None)

    runs = list(MigrationRun.objects.filter(workspace=workspace).order_by("created_at"))
    assert [(run.status, run.destination) for run in runs] == [
        (MigrationRun.Status.SUCCESS, ""),
        (MigrationRun.Status.SUCCESS, "drive"),
    ]
    assert runs[0].download_errors == []
    assert runs[0].created_at == earlier
    assert runs[0].source_token.backend == "resana"
    assert runs[0].destination_token is None
    assert runs[1].destination_metadata == {"workspace_id": "root"}
    assert runs[1].is_truncated is True
    assert runs[1].download_errors[0]["id"] == "1"
    assert runs[1].upload_errors[0]["path"] == "b.pdf"
    assert runs[1].created_at == later
    assert runs[1].destination_token.backend == "drive"
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.migration_run_id == runs[0].pk
    assert second.migration_run_id == runs[1].pk
    assert workspace.current_migration_run() == runs[1]

    reset_run = MigrationRun.objects.get(workspace=reset)
    assert reset_run.status == MigrationRun.Status.CLEARED
    assert reset_run.source_token is None
    reset_task.refresh_from_db()
    assert reset_task.migration_run_id == reset_run.pk

    failed_run = MigrationRun.objects.get(workspace=failed)
    assert failed_run.status == MigrationRun.Status.FAILURE
    assert failed_run.destination == ""
    assert failed_run.download_errors[0]["id"] == "2"
    assert failed_run.upload_errors[0]["path"] == "d.pdf"
    assert failed_run.created_at == failed_at
    workspace.refresh_from_db()
    assert workspace.status == Workspace.Status.SUCCESS
    assert workspace.destination_metadata == {"drive": {"workspace_id": "root"}}


def test_copy_keeps_the_drive_token_exchanged_with_menshen():
    """A Drive run writes with the exchanged token, the ProConnect one stays."""
    expires_at = timezone.now() + timedelta(days=7)
    user = _legacy_user(
        oidc_access_token="oidc-access",
        drive_exchanged_token="enc-exchanged",
        drive_exchanged_token_expires_at=expires_at,
    )
    workspace = factories.WorkspaceFactory(
        status=Workspace.Status.SUCCESS,
        destination_statuses={"drive": Workspace.Status.SUCCESS},
        migration_user=user,
    )

    backfill.copy_tokens_and_migrations(apps, None)

    exchanged = Token.objects.get(user=user, backend="drive_exchanged")
    assert exchanged.access_token == "enc-exchanged"
    assert exchanged.refresh_token == ""
    assert exchanged.expires_at == expires_at
    assert Token.objects.filter(user=user, backend="drive").exists()
    run = MigrationRun.objects.get(workspace=workspace)
    assert run.destination_token == exchanged


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"id": "resana-id", "job_id": "job"}, MigrationRun.Status.PROCESSING),
        ({}, MigrationRun.Status.PENDING),
    ],
)
def test_copy_keeps_polling_a_submitted_resana_job(metadata, expected):
    """A Resana import job already submitted is copied PROCESSING, the status
    refresh_resana_jobs polls. A run not started yet stays PENDING."""
    workspace = factories.WorkspaceFactory(
        source_type="filesystem",
        status=Workspace.Status.PENDING,
        destination_statuses={"resana": Workspace.Status.PENDING},
        destination_metadata={"resana": metadata},
    )

    backfill.copy_tokens_and_migrations(apps, None)

    assert MigrationRun.objects.get(workspace=workspace).status == expected


def test_several_tokens_can_share_a_user_and_a_backend():
    """Each login is kept as history: no unique constraint."""
    user = factories.UserFactory()
    factories.TokenFactory.create_batch(2, user=user, backend=Token.Backend.RESANA)
    assert Token.objects.filter(user=user, backend=Token.Backend.RESANA).count() == 2


def test_latest_for_is_the_last_login_of_the_user_on_the_backend():
    """Older logins, other platforms and other users are left out."""
    user = factories.UserFactory()
    factories.TokenFactory(user=user, backend=Token.Backend.RESANA)
    latest = factories.TokenFactory(user=user, backend=Token.Backend.RESANA)
    factories.TokenFactory(user=user, backend=Token.Backend.DRIVE)
    factories.TokenFactory(backend=Token.Backend.RESANA)

    assert Token.objects.latest_for(user, Token.Backend.RESANA) == latest
    assert Token.objects.latest_for(factories.UserFactory(), "resana") is None


def test_a_token_belongs_to_a_known_platform():
    """The backend is one of the platforms that hold user credentials."""
    with pytest.raises(ValidationError):
        factories.TokenFactory(backend="osmose")
    assert (
        str(factories.TokenFactory.build(user_id="u-1")) == "drive token for user u-1"
    )


def test_one_token_serves_both_sides_of_a_run():
    """A Resana to Resana run points twice at the same row, not at a copy."""
    token = factories.TokenFactory(backend=Token.Backend.RESANA)
    run = factories.MigrationRunFactory(
        user=token.user,
        destination="resana",
        source_token=token,
        destination_token=token,
    )
    assert Token.objects.filter(user=token.user).count() == 1
    assert list(token.source_migration_runs.all()) == [run]
    assert list(token.destination_migration_runs.all()) == [run]


def test_deleting_a_run_keeps_its_task_history():
    """The task and its integrity report outlive the run."""
    run = factories.MigrationRunFactory()
    info = _run(run.workspace, _task("kept", "SUCCESS", timezone.now()))
    info.migration_run = run
    info.save()

    run.delete()

    info.refresh_from_db()
    assert info.migration_run is None


@pytest.mark.parametrize("status", MigrationRun.IN_PROGRESS_STATUSES)
def test_a_workspace_has_a_single_run_in_progress(status):
    """A second run is refused while one is at any step."""
    run = factories.MigrationRunFactory(status=status)
    with pytest.raises(ValidationError, match="already in progress"):
        factories.MigrationRunFactory(workspace=run.workspace)


def test_a_workspace_keeps_every_succeeded_run():
    """A success that proves wrong stays as history beside the next one."""
    first = factories.MigrationRunFactory(status=MigrationRun.Status.SUCCESS)
    second = factories.MigrationRunFactory(
        workspace=first.workspace, status=MigrationRun.Status.SUCCESS
    )
    assert first.workspace.current_migration_run() == second


def test_current_migration_run_shows_the_run_in_progress_first():
    """In progress, else the latest run. A cleared run is not shown."""
    workspace = factories.WorkspaceFactory()
    cleared = factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.CLEARED
    )
    assert workspace.current_migration_run() is None

    in_progress = factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.PROCESSING
    )
    failed = factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.FAILURE
    )
    assert workspace.current_migration_run() == in_progress

    in_progress.status = MigrationRun.Status.SUCCESS
    in_progress.save()
    assert workspace.current_migration_run() == failed

    failed.clear()
    assert workspace.current_migration_run() == in_progress
    assert cleared not in MigrationRun.objects.by_relevance()


def test_current_migration_run_costs_one_query(django_assert_num_queries):
    """The displayed run is read in a single query."""
    run = factories.MigrationRunFactory(status=MigrationRun.Status.FAILURE)
    with django_assert_num_queries(1):
        assert run.workspace.current_migration_run() == run


def test_a_list_of_workspaces_reads_its_runs_in_one_query(
    django_assert_num_queries,
):
    """The prefetch serves current_migration_run without a query per workspace."""
    shown = {}
    for status in MigrationRun.Status:
        run = factories.MigrationRunFactory(status=status)
        shown[run.workspace_id] = None if status == "CLEARED" else run
    shown[factories.WorkspaceFactory().pk] = None

    with django_assert_num_queries(2):
        workspaces = list(
            Workspace.objects.prefetch_related(prefetch_migration_runs_by_relevance())
        )
        assert {
            workspace.pk: workspace.current_migration_run() for workspace in workspaces
        } == shown


def test_a_run_without_its_own_credentials_has_empty_unsaved_ones():
    """Never the user's last logins: the run fails as with expired tokens."""
    user = factories.UserFactory()
    factories.TokenFactory(user=user, backend=Token.Backend.RESANA)
    factories.TokenFactory(user=user, backend=Token.Backend.DRIVE)
    run = factories.MigrationRunFactory(user=user)

    for credential in (run.resana_credential(), run.drive_credential()):
        assert credential._state.adding  # pylint: disable=protected-access
        assert credential.user == user
        assert credential.access_token == ""


@pytest.mark.parametrize("status", list(MigrationRun.Status))
def test_clearing_a_run_hides_it_from_the_workspace(status):
    """Whatever its outcome, a cleared run is kept but no longer displayed."""
    run = factories.MigrationRunFactory(status=status)
    run.clear()
    run.refresh_from_db()
    assert run.status == MigrationRun.Status.CLEARED
    assert run.workspace.current_migration_run() is None


@pytest.mark.parametrize(
    "status", [MigrationRun.Status.PENDING, MigrationRun.Status.PROCESSING]
)
@pytest.mark.parametrize(
    "outcome", [MigrationRun.Status.SUCCESS, MigrationRun.Status.FAILURE]
)
def test_finishing_a_run_in_progress_saves_its_outcome(status, outcome):
    run = factories.MigrationRunFactory(status=status)

    assert run.finish(outcome) is True

    assert run.status == outcome
    run.refresh_from_db()
    assert run.status == outcome


@pytest.mark.parametrize(
    "status",
    [
        MigrationRun.Status.CLEARED,
        MigrationRun.Status.SUCCESS,
        MigrationRun.Status.FAILURE,
    ],
)
def test_finishing_a_run_no_longer_in_progress_changes_nothing(status):
    """A run cleared while its export ran stays cleared, and a finished run
    keeps its outcome."""
    run = factories.MigrationRunFactory(status=MigrationRun.Status.PROCESSING)
    MigrationRun.objects.filter(id=run.id).update(status=status)

    assert run.finish(MigrationRun.Status.SUCCESS) is False

    run.refresh_from_db()
    assert run.status == status


@pytest.mark.parametrize(
    ("status", "cleared"),
    [
        (MigrationRun.Status.PENDING, True),
        (MigrationRun.Status.PROCESSING, True),
        (MigrationRun.Status.SUCCESS, False),
        (MigrationRun.Status.FAILURE, False),
    ],
)
def test_clearing_a_run_in_progress_leaves_a_finished_one(status, cleared):
    """clear_in_progress() clears a run in progress only: a finished run keeps
    its outcome."""
    run = factories.MigrationRunFactory(status=MigrationRun.Status.PROCESSING)
    MigrationRun.objects.filter(id=run.id).update(status=status)

    assert run.clear_in_progress() is cleared

    run.refresh_from_db()
    assert run.status == (MigrationRun.Status.CLEARED if cleared else status)


@pytest.mark.parametrize(
    "status", [MigrationRun.Status.PENDING, MigrationRun.Status.CLEARED]
)
def test_a_run_finishes_only_as_success_or_failure(status):
    run = factories.MigrationRunFactory(status=MigrationRun.Status.PROCESSING)

    with pytest.raises(ValueError, match="SUCCESS or FAILURE"):
        run.finish(status)

    run.refresh_from_db()
    assert run.status == MigrationRun.Status.PROCESSING


def test_a_run_builds_the_failed_files_csv_of_its_own_errors():
    """The CSV comes from the run's errors, not the workspace's."""
    run = factories.MigrationRunFactory(
        download_errors=[{"id": "1", "name": "a.pdf", "path": "d/a.pdf", "error": "x"}],
        upload_errors=[{"destination": "gone", "path": "d/b.pdf", "error": "too_big"}],
    )
    rows = run.get_failed_files_csv("Resana").lstrip("\ufeff").splitlines()
    assert rows[1].startswith("d/a.pdf;a.pdf;Récupération depuis Resana;")
    assert rows[2] == "d/b.pdf;b.pdf;Envoi vers gone;Fichier refusé par gone;too_big"
    assert run.workspace.get_failed_files_csv("Resana") is None


@pytest.mark.parametrize(
    "status, workspace_status",
    [
        (MigrationRun.Status.PENDING, Workspace.Status.PENDING),
        (MigrationRun.Status.PROCESSING, Workspace.Status.PENDING),
        (MigrationRun.Status.SUCCESS, Workspace.Status.SUCCESS),
        (MigrationRun.Status.FAILURE, Workspace.Status.FAILURE),
        (MigrationRun.Status.CLEARED, Workspace.Status.NONE),
    ],
)
def test_a_run_status_is_named_like_the_workspace_api(status, workspace_status):
    assert MigrationRun(status=status).workspace_status == workspace_status


def test_set_status_saves_only_the_status():
    run = factories.MigrationRunFactory(destination_metadata={"id": "r-1"})
    MigrationRun.objects.filter(id=run.id).update(destination_metadata={"id": "r-2"})

    run.set_status(MigrationRun.Status.PROCESSING)

    run.refresh_from_db()
    assert run.status == MigrationRun.Status.PROCESSING
    assert run.destination_metadata == {"id": "r-2"}


def test_latest_migration_runs_keeps_the_most_relevant_run_of_each_destination():
    """One run per destination: the one in progress, else the latest; cleared
    runs and runs copied without a destination are left out."""
    workspace = factories.WorkspaceFactory()
    factories.MigrationRunFactory(
        workspace=workspace, destination="drive", status="FAILURE"
    )
    drive = factories.MigrationRunFactory(
        workspace=workspace, destination="drive", status="PROCESSING"
    )
    archive = factories.MigrationRunFactory(
        workspace=workspace, destination="archive", status="SUCCESS"
    )
    factories.MigrationRunFactory(
        workspace=workspace, destination="resana", status="CLEARED"
    )
    factories.MigrationRunFactory(workspace=workspace, destination="", status="SUCCESS")

    assert workspace.latest_migration_runs() == {"drive": drive, "archive": archive}
    assert workspace.latest_migration_run("drive") == drive
    assert workspace.latest_migration_run("resana") is None
    prefetched = Workspace.objects.prefetch_related(
        prefetch_migration_runs_by_relevance()
    ).get(id=workspace.id)
    assert prefetched.latest_migration_runs() == {"drive": drive, "archive": archive}


@pytest.mark.parametrize(
    "statuses",
    [
        {},
        {"drive": "CLEARED"},
        {"drive": "SUCCESS", "archive": "PROCESSING"},
        {"drive": "SUCCESS", "archive": "FAILURE"},
    ],
)
def test_the_workspace_api_values_come_from_the_runs(statuses):
    """destination_statuses, destination_metadata and is_truncated show the
    runs like the Workspace columns they replace."""
    workspace = factories.WorkspaceFactory()
    for destination, status in statuses.items():
        factories.MigrationRunFactory(
            workspace=workspace,
            destination=destination,
            status=status,
            destination_metadata={"key": destination},
            is_truncated=destination == "archive",
        )
    shown = {
        destination: status
        for destination, status in statuses.items()
        if status != "CLEARED"
    }

    assert workspace.run_destination_statuses == {
        destination: MigrationRun(status=status).workspace_status
        for destination, status in shown.items()
    }
    assert workspace.run_destination_metadata == {
        destination: {"key": destination} for destination in shown
    }
    assert workspace.run_is_truncated is ("archive" in shown)


@pytest.mark.parametrize(
    "statuses, expected",
    [
        ([], Workspace.Status.NONE),
        ([("drive", "CLEARED")], Workspace.Status.NONE),
        ([("drive", "PROCESSING")], Workspace.Status.PENDING),
        ([("drive", "FAILURE")], Workspace.Status.FAILURE),
        ([("drive", "SUCCESS")], Workspace.Status.SUCCESS),
        # Oldest first: the latest run wins, even without a destination.
        ([("drive", "FAILURE"), ("drive", "SUCCESS")], Workspace.Status.SUCCESS),
        ([("drive", "SUCCESS"), ("", "FAILURE")], Workspace.Status.FAILURE),
        ([("drive", "PENDING"), ("drive", "FAILURE")], Workspace.Status.PENDING),
    ],
)
def test_the_workspace_status_is_the_status_of_its_most_relevant_run(
    statuses, expected
):
    """run_status shows the run current_migration_run returns, and
    current_run_status() sorts and filters the workspaces on the same value."""
    workspace = factories.WorkspaceFactory()
    for destination, status in statuses:
        factories.MigrationRunFactory(
            workspace=workspace, destination=destination, status=status
        )

    assert workspace.run_status == expected
    annotated = Workspace.objects.annotate(shown=current_run_status()).get(
        id=workspace.id
    )
    assert annotated.shown == expected


@pytest.mark.parametrize("status", MigrationRun.Status.values)
def test_current_run_status_names_each_status_like_workspace_status(status):
    """The SQL expression the list sorts on and the Python property the API
    shows must name every run status alike."""
    run = factories.MigrationRunFactory(status=status)

    annotated = Workspace.objects.annotate(shown=current_run_status()).get(
        id=run.workspace_id
    )

    assert annotated.shown == run.workspace_status


def test_current_run_status_of_a_destination_reads_its_latest_run():
    workspace = factories.WorkspaceFactory()
    factories.MigrationRunFactory(
        workspace=workspace, destination="archive", status="SUCCESS"
    )
    factories.MigrationRunFactory(
        workspace=workspace, destination="drive", status="PROCESSING"
    )

    annotated = Workspace.objects.annotate(
        archive=current_run_status("archive"),
        drive=current_run_status("drive"),
        resana=current_run_status("resana"),
    ).get(id=workspace.id)

    assert (annotated.archive, annotated.drive, annotated.resana) == (
        Workspace.Status.SUCCESS,
        Workspace.Status.PENDING,
        Workspace.Status.NONE,
    )


def test_prefetched_runs_come_with_their_relations(django_assert_num_queries):
    """The relations named to the prefetch are read without another query,
    and so is the latest run of a destination."""
    factories.MigrationRunFactory(destination="drive")
    workspace = Workspace.objects.prefetch_related(
        prefetch_migration_runs_by_relevance("user")
    ).get()

    with django_assert_num_queries(0):
        assert workspace.current_migration_run().user.email
        assert workspace.latest_migration_run("drive") is not None


def test_a_run_migrates_a_path_once():
    """A path is tracked once per run: the next run tracks it again."""
    run = factories.MigrationRunFactory(status=MigrationRun.Status.FAILURE)
    MigratedItem.objects.create(
        run=run, path="a/b.txt", kind=MigratedItem.Kind.FILE, item_id="1"
    )

    with pytest.raises(ValidationError):
        MigratedItem.objects.create(
            run=run, path="a/b.txt", kind=MigratedItem.Kind.FILE, item_id="2"
        )

    resumption = factories.MigrationRunFactory(
        workspace=run.workspace, resumed_from=run
    )
    MigratedItem.objects.create(
        run=resumption, path="a/b.txt", kind=MigratedItem.Kind.FILE, item_id="1"
    )


def test_a_run_resumes_a_failed_run_of_its_workspace_and_destination():
    """Resuming another workspace's run, or a run not failed, is refused."""
    failed = factories.MigrationRunFactory(status=MigrationRun.Status.FAILURE)

    with pytest.raises(ValidationError, match="its workspace and destination"):
        factories.MigrationRunFactory(resumed_from=failed)
    with pytest.raises(ValidationError, match="its workspace and destination"):
        factories.MigrationRunFactory(
            workspace=failed.workspace, destination="archive", resumed_from=failed
        )

    succeeded = factories.MigrationRunFactory(status=MigrationRun.Status.SUCCESS)
    with pytest.raises(ValidationError, match="Only a failed run"):
        factories.MigrationRunFactory(
            workspace=succeeded.workspace, resumed_from=succeeded
        )

    resumption = factories.MigrationRunFactory(
        workspace=failed.workspace, resumed_from=failed
    )
    # The resumed run cleared afterwards does not block the resumption.
    failed.clear()
    resumption.set_status(MigrationRun.Status.PROCESSING)


def test_a_run_resumes_the_items_migrated_along_its_resumed_runs():
    """The items of every run resumed, not of the run itself, MIGRATED only."""
    first = factories.MigrationRunFactory(status=MigrationRun.Status.FAILURE)
    second = factories.MigrationRunFactory(
        workspace=first.workspace, resumed_from=first
    )
    second.set_status(MigrationRun.Status.FAILURE)
    third = factories.MigrationRunFactory(
        workspace=first.workspace, resumed_from=second
    )
    for run, path, status in [
        (first, "a.txt", MigratedItem.Status.MIGRATED),
        (first, "b.txt", MigratedItem.Status.CREATED),
        (second, "c.txt", MigratedItem.Status.MIGRATED),
        (third, "d.txt", MigratedItem.Status.MIGRATED),
    ]:
        MigratedItem.objects.create(
            run=run, path=path, kind=MigratedItem.Kind.FILE, item_id=path, status=status
        )

    assert third.resumed_runs() == [second, first]
    assert set(third.resumed_items().values_list("path", flat=True)) == {
        "a.txt",
        "c.txt",
    }
    assert not first.resumed_items().exists()
