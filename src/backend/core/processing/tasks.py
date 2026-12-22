import os
from enum import StrEnum

from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone
from django.utils.translation import gettext as _

import structlog
from celery import states
from celery.signals import before_task_publish, task_failure, task_success
from django_celery_results.models import TaskResult

from core.analytics import local_files_stats, posthog_capture, workspaces_counts
from core.backends.destination import DestinationRegistry
from core.backends.organization_sync import release_organization_sync
from core.backends.source import (
    SourceFolder,
    SourceManager,
    truncate_folder_files,
)
from core.destinations.drive.drive_backend import DriveFolderDeleted, DriveTokenExpired
from core.mails_manager import MailsManager
from core.models import ExtraTaskInfo, FeatureFlag, MigrationRun, User, Workspace
from core.processing.folder_creator import FolderCreator
from core.processing.folder_helper import ArchiveManager
from core.processing.integrity import IntegrityTracker, Stage
from core.processing.rejected_files import RejectedFilesArchive
from core.processing.token_status import log_token_status
from core.sources.resana.token_manager import ResanaTokenExpired
from core.utils import get_dir_size, is_feature, sizeof_fmt

from main.celery_app import app

logger = structlog.get_logger(__name__)


class FailureReason(StrEnum):
    """Failures the user can fix alone, after which the run can be relaunched."""

    RESANA_TOKEN_ERROR = "resana_token_error"  # noqa: S105
    DRIVE_TOKEN_ERROR = "drive_token_error"  # noqa: S105


def get_retryable_failure_reason(exception, run) -> FailureReason | None:
    """Why a run failed, when logging in again is enough to relaunch it.

    None once a folder was created on Drive: relaunching would duplicate it.
    """
    if run.destination_metadata.get("workspace_id"):
        return None
    if isinstance(exception, ResanaTokenExpired):
        return FailureReason.RESANA_TOKEN_ERROR
    if isinstance(exception, DriveTokenExpired):
        return FailureReason.DRIVE_TOKEN_ERROR
    return None


def _notify_removed_folder_permissions(run) -> None:
    """Email the starter about folder access and duplicate files.

    Each part is sent once. A duplicate list found after the access mail
    still goes out, without repeating the access paragraph.
    """
    workspace = run.workspace
    state = workspace.source_lock_state
    if not isinstance(state, dict):
        return
    granted = state.get("folders_granted_by_us") or []
    removed = state.get("permissions_removed") or []
    duplicates = state.get("duplicate_files") or []
    access_pending = bool(granted or removed) and not state.get("permissions_mail_sent")
    duplicates_pending = bool(duplicates) and not state.get("duplicate_files_mail_sent")
    if not access_pending and not duplicates_pending:
        return
    if access_pending:
        title = _("Les accès aux dossiers de l'espace %(title)s ont été limités") % {
            "title": workspace.title
        }
    else:
        title = _("Des fichiers en double dans l'espace %(title)s ont été détectés") % {
            "title": workspace.title
        }
    try:
        MailsManager().send_migration_mail(
            run.user,
            run,
            "folder_permissions_removed",
            {
                "title": title,
                "access_limited": access_pending,
                "removed_folders": (
                    [item.get("name") or item.get("id") for item in removed]
                    if access_pending
                    else []
                ),
                "duplicate_files": duplicates if duplicates_pending else [],
            },
        )
    except Exception:  # pylint: disable=broad-exception-caught
        # Broad on purpose: rendering, SMTP, or the DB can fail in many ways, and
        # this runs in the export task's finally - a notification failure must not
        # mask the migration's own exception.
        logger.exception(
            "Could not email folder access limits for workspace %s",
            workspace.id,
        )
        return
    sent = {}
    if access_pending:
        sent["permissions_mail_sent"] = True
    if duplicates_pending:
        sent["duplicate_files_mail_sent"] = True
    workspace.source_lock_state.update(sent)
    try:
        workspace.save(update_fields=["source_lock_state"])
    except DatabaseError:
        logger.exception(
            "Could not record the permissions mail as sent for workspace %s",
            workspace.id,
        )


def list_work_dir():
    logger.info("Listing work dir")
    os.makedirs(settings.APP_WORK_DIR, exist_ok=True)
    with os.scandir(settings.APP_WORK_DIR) as it:
        for entry in it:
            size = 0
            if entry.is_dir():
                size = get_dir_size(entry.path)
            elif entry.is_file():
                size = entry.stat().st_size
            size_fmt = sizeof_fmt(size)
            logger.info("%s %s (%s)", entry.name, size_fmt, size)


def list_workspace_dir(workspace: Workspace):
    logger.info("Listing workspace dir")
    creator = FolderCreator()
    path = creator.get_workspace_path(workspace)
    files = []
    for root, _, filenames in os.walk(path):
        for filename in filenames:
            files.append(os.path.join(root, filename))

    logger.info("Listing %s files", len(files))
    for file in files:
        size = os.stat(file).st_size
        size_formatted = sizeof_fmt(size)
        logger.info("File: %s %s (%s) ...", file, size_formatted, size)


def cleanup_workspace_dir(workspace: Workspace):
    logger.info("Cleaning up %s directory ...", workspace.id)
    creator = FolderCreator()
    creator.delete_folder(workspace)
    archive_manager = ArchiveManager()
    archive_manager.delete_archive(workspace)
    logger.info("Cleaned up %s directory !", workspace.id)
    list_work_dir()


def debug_folder(folder: SourceFolder):
    logger.info("Debugging folder")

    def aux(f: SourceFolder, depth=0):
        logger.info(" " * depth + f.name)
        for child in f.children:
            aux(child, depth + 1)

    aux(folder)


def capture_migration_finished(
    extra_task: ExtraTaskInfo,
    run: MigrationRun,
    status: str,
    properties: dict | None = None,
):
    """Send migration_finished, with the run's properties read now unless given.

    The workspaces counts are always read now, from the saved statuses.
    """
    if properties is None:
        properties = migration_finished_properties(extra_task, run, status)
    posthog_capture(
        "migration_finished",
        extra_task.user,
        {**properties, "$set": workspaces_counts(extra_task.user)},
        run=run,
    )


def _get_run(data) -> MigrationRun:
    """The run of an export task.

    Tasks queued before MigrationRun only name their workspace: its run in
    progress, copied by migration 0036, stands for them.
    """
    if run_data := data.get("migration_run"):
        return MigrationRun.objects.select_related("workspace", "user").get(
            id=run_data["id"]
        )
    return (
        MigrationRun.objects.in_progress()
        .select_related("workspace", "user")
        .get(workspace_id=data["workspace"]["id"])
    )


def migration_finished_properties(
    extra_task: ExtraTaskInfo,
    run: MigrationRun,
    status: str,
    failure_reason: str | None = None,
) -> dict:
    """The run's migration_finished properties: read before the local folder is
    deleted."""
    workspace = extra_task.workspace
    integrity_summary = extra_task.integrity_report.get("summary", {})
    return {
        "status": status,
        "failure_reason": failure_reason,
        "is_truncated": run.is_truncated,
        "download_errors_count": len(run.download_errors),
        "upload_errors_count": len(run.upload_errors),
        "integrity_check_passed": extra_task.has_integrity_check_passed,
        "has_integrity_check_passed": extra_task.has_integrity_check_passed,
        "migrated_files_count": integrity_summary.get("migrated_files_count"),
        "source_files_count": integrity_summary.get("source_files_count"),
        "analysis_unfinished_count": (
            integrity_summary.get("stages", {}).get(Stage.ANALYSIS_UNFINISHED, 0)
            if integrity_summary
            else None
        ),
        "duration_seconds": (
            timezone.now() - extra_task.task_result.date_created
        ).total_seconds(),
        # Called before cleanup_workspace_dir, the local folder still exists.
        **local_files_stats(FolderCreator().get_workspace_path(workspace)),
    }


@app.task(bind=True)
def export(self, data):  # pylint: disable=unused-argument
    run = _get_run(data)
    workspace = run.workspace
    user = run.user
    # The logs of the migration, its end handlers included, tell its workspace
    structlog.contextvars.bind_contextvars(
        workspace_id=str(workspace.id), migration_run_id=str(run.id)
    )
    logger.info("Starting workspace %s ...", workspace.id)
    logger.info(
        "Workspace title: %s, destination: %s", workspace.title, run.destination
    )
    if not run.mark_processing():
        # migration_run_id is bound in the contextvars above.
        logger.warning("migration_run_not_pending", status=run.status)
        return False
    RejectedFilesArchive.clear_previous_runs(run)
    log_token_status(
        logger,
        f"Before migrating workspace {workspace.id}",
        user,
        resana=workspace.source_type == "resana",
        drive=run.destination == "drive",
        run=run,
    )

    source_backend = SourceManager().get_backend()
    list_work_dir()

    try:
        logger.info("Calling begin_export ...")
        source_backend.begin_export(run)

        logger.info("Calling get_workspace_structure ...")
        folder = source_backend.get_workspace_structure(run)
        debug_folder(folder)
        # Snapshots the source tree, so it must be created before truncation.
        integrity_tracker = IntegrityTracker(workspace, folder)

        file_limit = settings.MIGRATION_FILE_LIMIT_PER_WORKSPACE
        if file_limit > 0:
            run.is_truncated = truncate_folder_files(folder, file_limit)
            run.save(update_fields=["is_truncated", "updated_at"])
            logger.info(
                "File limit %s applied, is_truncated=%s",
                file_limit,
                run.is_truncated,
            )
        integrity_tracker.set_kept_files(folder)

        run_failed = True
        try:
            _export_workspace(run, folder, source_backend, integrity_tracker)
            run_failed = False
        finally:
            # Before the task_success/task_failure handlers delete the local folder.
            integrity_tracker.save(self.request.id, run_failed=run_failed)
    finally:
        logger.info("Calling finalize_export ...")
        source_backend.finalize_export(run)
        # Folder restrictions stay even when the migration itself failed.
        _notify_removed_folder_permissions(run)

    logger.info("Task done")

    return True


def _export_workspace(run, folder, source_backend, integrity_tracker):
    workspace = run.workspace
    logger.info("Calling create_folder ...")
    creator = FolderCreator()
    integrity_tracker.set_retrieval(creator, creator.get_workspace_path(workspace))
    try:
        local_path = creator.create_folder(
            workspace,
            folder,
            source_backend,
            resumed_ids=frozenset(
                run.resumed_items()
                .exclude(source_id="")
                .values_list("source_id", flat=True)
            ),
        )
    finally:
        # Also when an expired source token stopped the downloads midway.
        if creator.failed_files:
            run.download_errors = creator.failed_files
            run.save(update_fields=["download_errors", "updated_at"])
            logger.warning(
                "%s file(s) failed to download: %s",
                len(creator.failed_files),
                creator.failed_files,
            )

    to_download = creator.files_count - len(creator.migrated_ids)
    if to_download and creator.files_success == 0:
        raise RuntimeError(
            f"All {to_download} file(s) failed to download for "
            f"workspace {workspace.id}"
        )

    list_workspace_dir(workspace)

    logger.info("Calling prepare_export ...")
    source_backend.prepare_export(run, local_path)

    dest_backend = DestinationRegistry.get(run.destination)
    logger.info("Calling %s export ...", dest_backend.name)
    # Registered first so a destination that fails midway is still checked.
    integrity_tracker.add_exported_destination(dest_backend)
    dest_backend.export(
        run,
        local_path,
        source_ids={
            path: source_id
            for source_id, path in (
                creator.written_folders | creator.written_files
            ).items()
        },
    )


@app.task
def sync_organization_workspaces(user_id, source_id):
    """Refresh the shared workspaces of one organization on the configured source.

    Runs in Celery: two portal calls per space would outlast Gunicorn's request
    timeout on a large organization. The lock claimed by the view is dropped
    when the task ends, even on failure, so the admin can retry at once.
    """
    try:
        user = User.objects.get(id=user_id)
        SourceManager().sync_organization_workspaces(user, source_id)
    finally:
        release_organization_sync(source_id)


# From https://github.com/celery/django-celery-results/issues/286#issuecomment-1279161047
@before_task_publish.connect
def create_task_result_on_publish(sender=None, headers=None, body=None, **kwargs):  # pylint: disable=unused-argument
    if "task" not in headers:
        return

    TaskResult.objects.store_result(
        "application/json",
        "utf-8",
        headers["id"],
        None,
        states.PENDING,
        task_name=headers["task"],
        task_args=headers["argsrepr"],
        task_kwargs=headers["kwargsrepr"],
    )


def _finished_task_run(sender):
    """The ExtraTaskInfo and run of a finished export task, or None."""
    task_result = TaskResult.objects.filter(task_id=sender.request.id).first()
    if task_result is None:
        return None
    extra_task = (
        ExtraTaskInfo.objects.select_related("workspace", "migration_run", "user")
        .filter(task_result=task_result)
        .first()
    )
    if extra_task is None or extra_task.migration_run is None:
        return None
    return extra_task, extra_task.migration_run


@task_success.connect
def task_success(sender=None, result=None, **kwargs):  # pylint: disable=unused-argument
    if result is False:
        # export() did not start the run: nothing migrated, nothing to clean.
        return
    found = _finished_task_run(sender)
    if found is None:
        return
    extra_task, run = found
    capture_migration_finished(extra_task, run, "success")

    cleanup_workspace_dir(extra_task.workspace)


@task_failure.connect
def task_failure(sender=None, **kwargs):
    found = _finished_task_run(sender)
    if found is None:
        return
    extra_task, run = found
    workspace = extra_task.workspace
    exception = kwargs.get("exception")
    reason = get_retryable_failure_reason(exception, run)
    logger.warning(
        "migration_failed",
        failure_reason=reason,
        exception_type=type(exception).__name__ if exception else None,
        has_drive_folder=bool(run.destination_metadata.get("workspace_id")),
        destination=run.destination,
    )

    run.refresh_from_db()
    folder_deleted = isinstance(exception, DriveFolderDeleted)
    if reason is None:
        saved = run.finish(MigrationRun.Status.FAILURE)
        if saved:
            if folder_deleted:
                # Nothing left to resume: cleared, the workspace can be migrated
                # anew.
                for failed in [run, *run.resumed_runs()]:
                    failed.clear()
                logger.info("migration_runs_cleared_drive_folder_deleted")
            capture_migration_finished(extra_task, run, "failure")
        cleanup_workspace_dir(workspace)
    else:
        # Read first: the cleanup deletes the local files.
        properties = migration_finished_properties(extra_task, run, "failure", reason)
        # Before the clear: a relaunch must not find its local folder deleted.
        cleanup_workspace_dir(workspace)
        # Cleared, the workspace counts as never migrated and can be relaunched.
        saved = run.clear_in_progress()
        if saved:
            logger.info("migration_run_cleared_for_retry", failure_reason=reason)
            # After the clear, so the workspace counts as not migrated.
            capture_migration_finished(extra_task, run, "failure", properties)
    if not saved:
        # Finished or cleared meanwhile (logged by the run): a run that
        # succeeded already told its user, one cleared by an admin is hidden.
        return

    mail_manager = MailsManager()
    if reason is None:
        user = extra_task.user
        # The run the user would find a Resume button on (cleared: none).
        resumable = workspace.resumable_run(user) == run and is_feature(
            FeatureFlag.Name.RESUME_FAILED_MIGRATIONS, user
        )
        logger.info("fail_mail_sent", resumable=resumable)
        mail_manager.send_fail_mail(user, run, resumable=resumable)
        return
    if reason == FailureReason.DRIVE_TOKEN_ERROR:
        service_label = DestinationRegistry.get("drive").label
    else:
        service_label = SourceManager().get_backend().label
    mail_manager.send_token_error_mail(extra_task.user, run, service_label)
