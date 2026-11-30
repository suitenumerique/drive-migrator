"""Copy the stored credentials and runs into Token and MigrationRun.

Kept apart from the schema and the constraint: on PostgreSQL, rows written
with deferred foreign keys block a later ALTER TABLE in the same transaction
("pending trigger events"). Django runs each migration in its own transaction.

User and Workspace columns are left in place: this is a one-shot copy, and
they keep being written until the code reads the new models.
"""

from collections import defaultdict

from django.db import migrations

# Rows written per query, and workspaces whose runs are copied together: the
# task history is never loaded whole.
_BATCH_SIZE = 500

# Workspace statuses that describe a run. NONE describes none.
_RUN_STATUSES = {"PENDING", "SUCCESS", "FAILURE"}

# A Workspace destination status as a run status. NONE: not started yet.
_DESTINATION_RUN_STATUS = {
    "NONE": "PENDING",
    "PENDING": "PENDING",
    "SUCCESS": "SUCCESS",
    "FAILURE": "FAILURE",
}


def _extra_info(user):
    """Copy the platform values that have no generic column.

    The keys are the old column names. Token does not know them.
    """
    extra_info = {}
    if user.resana_session_id:
        extra_info["resana_session_id"] = user.resana_session_id
    if user.resana_csrf_token:
        extra_info["resana_csrf_token"] = user.resana_csrf_token
    return extra_info


def _has_resana_credential(user):
    return bool(
        user.resana_access_token
        or user.resana_refresh_token
        or user.resana_token_expires_at
        or user.resana_session_id
        or user.resana_csrf_token
    )


def _has_oidc_credential(user):
    return bool(
        user.oidc_access_token or user.oidc_refresh_token or user.oidc_token_expires_at
    )


def _copy_tokens(user_model, token_model):
    """Return the copied token for each (user, backend)."""
    copied = {}
    for user in user_model.objects.all().iterator():
        if _has_resana_credential(user):
            copied[(user.pk, "resana")] = token_model(
                user_id=user.pk,
                backend="resana",
                access_token=user.resana_access_token,
                refresh_token=user.resana_refresh_token,
                expires_at=user.resana_token_expires_at,
                extra_info=_extra_info(user),
            )
        if _has_oidc_credential(user):
            copied[(user.pk, "drive")] = token_model(
                user_id=user.pk,
                backend="drive",
                access_token=user.oidc_access_token,
                refresh_token=user.oidc_refresh_token,
                expires_at=user.oidc_token_expires_at,
                extra_info={},
            )
        if user.drive_exchanged_token:
            copied[(user.pk, "drive_exchanged")] = token_model(
                user_id=user.pk,
                backend="drive_exchanged",
                access_token=user.drive_exchanged_token,
                expires_at=user.drive_exchanged_token_expires_at,
                extra_info={},
            )
    token_model.objects.bulk_create(copied.values(), batch_size=_BATCH_SIZE)
    return copied


def _earlier_status(task_status):
    """Status of a run older than the one stored on the workspace.

    A failure, a revoked task, or a task still unfinished is stored as FAILURE:
    it is no longer in progress.
    """
    if task_status == "SUCCESS":
        return "SUCCESS"
    return "FAILURE"


def _latest_run(workspace):
    """The run stored on the workspace, as a (destination, status, fields) tuple.

    A workspace has at most one destination: no run ever targeted two.
    """
    destination, status = next(
        iter((workspace.destination_statuses or {}).items()), ("", workspace.status)
    )
    metadata = (workspace.destination_metadata or {}).get(destination, {})
    run_status = _DESTINATION_RUN_STATUS.get(status, "FAILURE")
    if run_status == "PENDING" and destination == "resana" and metadata.get("job_id"):
        # Its import job is submitted: refresh_resana_jobs polls the runs
        # PROCESSING only.
        run_status = "PROCESSING"
    return (
        destination,
        run_status,
        {
            "destination_metadata": metadata,
            "is_truncated": workspace.is_truncated,
            "download_errors": workspace.download_errors or [],
            "upload_errors": [
                error
                for error in workspace.upload_errors or []
                # Entries without a destination came from Drive. A run whose
                # destination was not stored keeps them all.
                if not destination or error.get("destination", "drive") == destination
            ],
        },
    )


def _build_run(run_model, workspace, user_id, run, tokens):
    """The unsaved MigrationRun of one copied run."""
    destination, status, fields = run
    source_token = None
    if workspace.source_type == "resana":
        source_token = tokens.get((user_id, "resana"))
    destination_token = None
    if destination == "drive":
        # A token exchanged with Menshen is the one the run wrote Drive with.
        destination_token = tokens.get((user_id, "drive_exchanged")) or tokens.get(
            (user_id, "drive")
        )
    elif destination == "resana":
        destination_token = tokens.get((user_id, destination))
    return run_model(
        workspace_id=workspace.pk,
        user_id=user_id,
        destination=destination,
        status=status,
        source_token=source_token,
        destination_token=destination_token,
        **fields,
    )


_NO_DESTINATION = {
    "destination_metadata": {},
    "is_truncated": False,
    "download_errors": [],
    "upload_errors": [],
}


def _copy_runs(run_model, extra_model, workspaces, tokens):
    """Copy the runs of a batch of workspaces, in a few queries."""
    extras_by_workspace = defaultdict(list)
    for extra in extra_model.objects.filter(
        workspace_id__in=[workspace.pk for workspace in workspaces]
    ).select_related("task_result"):
        extras_by_workspace[extra.workspace_id].append(extra)

    # (run, created_at): created_at is auto_now_add, so it is written back
    # once the rows exist.
    runs = []
    linked_extras = []
    for workspace in workspaces:
        extras = sorted(
            extras_by_workspace[workspace.pk],
            key=lambda extra: (extra.task_result.date_created, extra.pk),
        )
        is_run = workspace.status in _RUN_STATUSES
        if not extras:
            if is_run:
                run = _build_run(
                    run_model,
                    workspace,
                    workspace.migration_user_id,
                    _latest_run(workspace),
                    tokens,
                )
                runs.append((run, workspace.updated_at))
            continue

        for extra in extras:
            if is_run and extra is extras[-1]:
                copied = _latest_run(workspace)
            elif is_run:
                status = _earlier_status(extra.task_result.status)
                copied = ("", status, _NO_DESTINATION)
            else:
                copied = ("", "CLEARED", _NO_DESTINATION)
            run = _build_run(
                run_model,
                workspace,
                extra.user_id or workspace.migration_user_id,
                copied,
                tokens,
            )
            runs.append((run, extra.task_result.date_created))
            extra.migration_run = run
            linked_extras.append(extra)

    run_model.objects.bulk_create([run for run, _ in runs], batch_size=_BATCH_SIZE)
    for run, created_at in runs:
        run.created_at = created_at
    run_model.objects.bulk_update(
        [run for run, _ in runs], ["created_at"], batch_size=_BATCH_SIZE
    )
    extra_model.objects.bulk_update(
        linked_extras, ["migration_run"], batch_size=_BATCH_SIZE
    )


def copy_tokens_and_migrations(apps, schema_editor):  # pylint: disable=unused-argument
    """Copy the credentials and runs already stored.

    One Token per stored credential. One MigrationRun per ExtraTaskInfo. Only
    the latest one gets the workspace columns and its destination: they
    describe no older run. A workspace reset to NONE has all its runs
    CLEARED.
    """
    user_model = apps.get_model("core", "User")
    token_model = apps.get_model("core", "Token")
    workspace_model = apps.get_model("core", "Workspace")
    run_model = apps.get_model("core", "MigrationRun")
    extra_model = apps.get_model("core", "ExtraTaskInfo")

    tokens = _copy_tokens(user_model, token_model)

    batch = []
    for workspace in workspace_model.objects.order_by("pk").iterator(
        chunk_size=_BATCH_SIZE
    ):
        batch.append(workspace)
        if len(batch) == _BATCH_SIZE:
            _copy_runs(run_model, extra_model, batch, tokens)
            batch = []
    if batch:
        _copy_runs(run_model, extra_model, batch, tokens)


def delete_copied_tokens_and_migrations(apps, schema_editor):  # pylint: disable=unused-argument
    """Drop the copied rows without deleting the task history they point at."""
    apps.get_model("core", "ExtraTaskInfo").objects.update(migration_run=None)
    apps.get_model("core", "MigrationRun").objects.all().delete()
    apps.get_model("core", "Token").objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0036_token_and_migrationrun"),
        ("django_celery_results", "0011_taskresult_periodic_task_name"),
    ]

    operations = [
        migrations.RunPython(
            copy_tokens_and_migrations, delete_copied_tokens_and_migrations
        ),
    ]
