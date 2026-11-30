"""Copy the stored credentials and runs into Token and MigrationRun.

Kept apart from the schema and the constraints: on PostgreSQL, rows written
with deferred foreign keys block a later ALTER TABLE in the same transaction
("pending trigger events"). Django runs each migration in its own transaction.
"""

from collections import defaultdict

from django.db import migrations

# Statuses stored on Workspace today. A run has no NONE.
_RUN_STATUSES = {"PENDING", "SUCCESS", "FAILURE"}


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
    """Status of a run that is not the latest one still stored on the workspace.

    A Celery success is stored as CLEARED so only one SUCCESS remains. A
    failure, a revoked task, or a task still unfinished is stored as FAILURE:
    it is no longer in progress.
    """
    if task_status == "SUCCESS":
        return "CLEARED"
    return "FAILURE"


def _snapshot(workspace):
    return {
        "destination_statuses": workspace.destination_statuses or {},
        "destination_metadata": workspace.destination_metadata or {},
        "members": workspace.members or [],
        "is_truncated": workspace.is_truncated,
        "source_lock_state": workspace.source_lock_state or {},
        "download_errors": workspace.download_errors or [],
        "upload_errors": workspace.upload_errors or [],
    }


def _empty_snapshot():
    return {
        "destination_statuses": {},
        "destination_metadata": {},
        "members": [],
        "is_truncated": False,
        "source_lock_state": {},
        "download_errors": [],
        "upload_errors": [],
    }


def _create_run(
    run_model, workspace, user_id, status, snapshot, created_at, tokens
):
    source_token = None
    if workspace.source_type == "resana":
        source_token = tokens.get((user_id, "resana"))
    run = run_model(
        workspace_id=workspace.pk,
        user_id=user_id,
        status=status,
        source_token=source_token,
        **snapshot,
    )
    run.save()
    drive = tokens.get((user_id, "drive"))
    if drive is not None and "drive" in snapshot["destination_statuses"]:
        run.destination_tokens.add(drive)
    if created_at is not None:
        run_model.objects.filter(pk=run.pk).update(created_at=created_at)
    return run


def copy_tokens_and_migrations(apps, schema_editor):
    """Copy the credentials and runs already stored.

    User and Workspace columns are left in place. One Token per stored
    credential. One MigrationRun per ExtraTaskInfo. The workspace columns,
    which only describe the latest run, are copied onto that latest run.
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

    task_result_ids = [
        extra.task_result_id
        for extras in extras_by_workspace.values()
        for extra in extras
    ]
    task_results = {
        task.pk: task
        for task in task_result_model.objects.filter(pk__in=task_result_ids)
    }

    for workspace in workspace_model.objects.all().iterator():
        extras = extras_by_workspace.get(workspace.pk, [])
        extras.sort(
            key=lambda extra: (
                task_results[extra.task_result_id].date_created,
                extra.pk,
            )
        )
        if not extras:
            if workspace.status not in _RUN_STATUSES:
                continue
            _create_run(
                run_model,
                workspace,
                workspace.migration_user_id,
                workspace.status,
                _snapshot(workspace),
                workspace.updated_at,
                tokens,
            )
            continue

        latest = extras[-1] if workspace.status in _RUN_STATUSES else None
        for extra in extras:
            task = task_results[extra.task_result_id]
            user_id = extra.user_id or workspace.migration_user_id
            if workspace.status == "NONE" or extra is not latest:
                status = (
                    "CLEARED"
                    if workspace.status == "NONE"
                    else _earlier_status(task.status)
                )
                snapshot = _empty_snapshot()
            else:
                status = workspace.status
                snapshot = _snapshot(workspace)
            run = _create_run(
                run_model,
                workspace,
                user_id,
                status,
                snapshot,
                task.date_created,
                tokens,
            )
            extra.migration_run = run
            extra.save(update_fields=["migration_run"])


def delete_copied_tokens_and_migrations(apps, schema_editor):
    """Drop the copied rows without deleting the task history they point at."""
    extra_model = apps.get_model("core", "ExtraTaskInfo")
    extra_model.objects.update(migration_run=None)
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
