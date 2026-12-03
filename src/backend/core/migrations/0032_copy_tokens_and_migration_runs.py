"""Copy the stored credentials and runs into Token and MigrationRun.

Kept apart from the schema and the constraint: on PostgreSQL, rows written
with deferred foreign keys block a later ALTER TABLE in the same transaction
("pending trigger events"). Django runs each migration in its own transaction.

User and Workspace columns are left in place: this is a one-shot copy, and
they keep being written until the code reads the new models.
"""

from collections import defaultdict

from django.db import migrations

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
            copied[(user.pk, "resana")] = token_model.objects.create(
                user_id=user.pk,
                backend="resana",
                access_token=user.resana_access_token,
                refresh_token=user.resana_refresh_token,
                expires_at=user.resana_token_expires_at,
                extra_info=_extra_info(user),
            )
        if _has_oidc_credential(user):
            copied[(user.pk, "drive")] = token_model.objects.create(
                user_id=user.pk,
                backend="drive",
                access_token=user.oidc_access_token,
                refresh_token=user.oidc_refresh_token,
                expires_at=user.oidc_token_expires_at,
                extra_info={},
            )
    return copied


def _earlier_status(task_status):
    """Status of a run older than the one stored on the workspace.

    A failure, a revoked task, or a task still unfinished is stored as FAILURE:
    it is no longer in progress.
    """
    if task_status == "SUCCESS":
        return "SUCCESS"
    return "FAILURE"


def _destination_runs(workspace):
    """Split the run stored on the workspace into one run per destination.

    Returns (destination, status, fields) tuples, destinations sorted by name.
    Upload errors and metadata go to their own destination. Only the first
    run in progress keeps its status: a workspace has at most one, so the
    others are CLEARED, kept as history but not displayed.
    """
    destination_statuses = workspace.destination_statuses or {}
    if not destination_statuses:
        destination_statuses = {"": workspace.status}
    metadata = workspace.destination_metadata or {}
    runs = []
    in_progress = False
    for destination in sorted(destination_statuses):
        status = _DESTINATION_RUN_STATUS.get(
            destination_statuses[destination], "FAILURE"
        )
        if status == "PENDING":
            if in_progress:
                status = "CLEARED"
            in_progress = True
        runs.append(
            (
                destination,
                status,
                {
                    "destination_metadata": metadata.get(destination, {}),
                    "is_truncated": workspace.is_truncated,
                    "download_errors": workspace.download_errors or [],
                    "upload_errors": [
                        error
                        for error in workspace.upload_errors or []
                        # Entries without a destination came from Drive.
                        if error.get("destination", "drive") == destination
                    ],
                },
            )
        )
    return runs


def _create_run(run_model, workspace, user_id, run, created_at, tokens):
    destination, status, fields = run
    source_token = None
    if workspace.source_type == "resana":
        source_token = tokens.get((user_id, "resana"))
    destination_token = None
    if destination in ("drive", "resana"):
        destination_token = tokens.get((user_id, destination))
    created = run_model.objects.create(
        workspace_id=workspace.pk,
        user_id=user_id,
        destination=destination,
        status=status,
        source_token=source_token,
        destination_token=destination_token,
        **fields,
    )
    if created_at is not None:
        run_model.objects.filter(pk=created.pk).update(created_at=created_at)
    return created


def _create_runs(run_model, workspace, user_id, runs, created_at, tokens):
    """Create the runs and return the first one, the task links to it."""
    created = [
        _create_run(run_model, workspace, user_id, run, created_at, tokens)
        for run in runs
    ]
    return created[0]


def copy_tokens_and_migrations(apps, schema_editor):  # pylint: disable=unused-argument
    """Copy the credentials and runs already stored.

    One Token per stored credential. One MigrationRun per ExtraTaskInfo,
    except the run stored on the workspace, which becomes one MigrationRun
    per destination. Older runs have no destination: the workspace columns
    only describe the latest one. A workspace reset to NONE has all its runs
    CLEARED.
    """
    user_model = apps.get_model("core", "User")
    token_model = apps.get_model("core", "Token")
    workspace_model = apps.get_model("core", "Workspace")
    run_model = apps.get_model("core", "MigrationRun")
    extra_model = apps.get_model("core", "ExtraTaskInfo")
    task_result_model = apps.get_model("django_celery_results", "TaskResult")

    tokens = _copy_tokens(user_model, token_model)

    extras_by_workspace = defaultdict(list)
    for extra in extra_model.objects.all():
        extras_by_workspace[extra.workspace_id].append(extra)

    task_results = {
        task.pk: task
        for task in task_result_model.objects.filter(
            pk__in=[
                extra.task_result_id
                for extras in extras_by_workspace.values()
                for extra in extras
            ]
        )
    }

    no_destination = {
        "destination_metadata": {},
        "is_truncated": False,
        "download_errors": [],
        "upload_errors": [],
    }

    for workspace in workspace_model.objects.all().iterator():
        extras = sorted(
            extras_by_workspace.get(workspace.pk, []),
            key=lambda extra: (
                task_results[extra.task_result_id].date_created,
                extra.pk,
            ),
        )
        is_run = workspace.status in _RUN_STATUSES
        if not extras:
            if is_run:
                _create_runs(
                    run_model,
                    workspace,
                    workspace.migration_user_id,
                    _destination_runs(workspace),
                    workspace.updated_at,
                    tokens,
                )
            continue

        for extra in extras:
            task = task_results[extra.task_result_id]
            user_id = extra.user_id or workspace.migration_user_id
            if is_run and extra is extras[-1]:
                runs = _destination_runs(workspace)
            elif is_run:
                runs = [("", _earlier_status(task.status), no_destination)]
            else:
                runs = [("", "CLEARED", no_destination)]
            extra.migration_run = _create_runs(
                run_model, workspace, user_id, runs, task.date_created, tokens
            )
            extra.save(update_fields=["migration_run"])


def delete_copied_tokens_and_migrations(apps, schema_editor):  # pylint: disable=unused-argument
    """Drop the copied rows without deleting the task history they point at."""
    apps.get_model("core", "ExtraTaskInfo").objects.update(migration_run=None)
    apps.get_model("core", "MigrationRun").objects.all().delete()
    apps.get_model("core", "Token").objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0031_token_and_migrationrun"),
        ("django_celery_results", "0011_taskresult_periodic_task_name"),
    ]

    operations = [
        migrations.RunPython(
            copy_tokens_and_migrations, delete_copied_tokens_and_migrations
        ),
    ]
