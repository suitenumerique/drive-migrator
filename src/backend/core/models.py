"""
Declare and configure the models for the core application
"""
import csv
import io
import posixpath
import uuid
from logging import getLogger

from django.conf import settings
from django.contrib.auth import models as auth_models
from django.contrib.auth.base_user import AbstractBaseUser
from django.core import validators
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Exists, OuterRef
from django.db.models.functions import MD5, Coalesce
from django.utils import timezone
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _

import structlog
from django_celery_results.models import TaskResult
from timezone_field import TimeZoneField

from core.backends.destination import DestinationRegistry

logger = getLogger(__name__)
struct_logger = structlog.get_logger(__name__)


# pylint: disable-next=fixme
# TODO: French only until the backend ships translations (.po), then switch
# these texts to English msgids wrapped in gettext.
FAILED_FILES_CSV_HEADER = ["Chemin", "Nom du fichier", "Étape", "Motif", "Code"]

DOWNLOAD_FAILED_CODE = "download_failed"

# MigrationRun statuses of a run not finished yet. Kept at module level so
# the unique constraint in MigrationRun.Meta can use it: Meta cannot read
# MigrationRun.Status. Keep these values in sync with MigrationRun.Status.
RUN_IN_PROGRESS_STATUSES = ["PENDING", "PROCESSING"]

# Attribute filled by prefetch_migration_runs_by_relevance.
RUNS_BY_RELEVANCE_ATTR = "migration_runs_by_relevance"


def failed_files_csv(
    download_errors: list, upload_errors: list, source_label: str
) -> str | None:
    """Return the CSV of the files a migration could not migrate, attached
    to its e-mail, or None when none failed.

    The raw download exception is left out: it may hold internal URLs and is
    already in the logs and the integrity report.
    """
    rows = [
        [
            error["path"],
            error["name"],
            f"Récupération depuis {source_label}",
            f"Le fichier n'a pas pu être récupéré depuis {source_label}",
            DOWNLOAD_FAILED_CODE,
        ]
        for error in download_errors
    ] + [_upload_error_row(error) for error in upload_errors]
    if not rows:
        return None

    # BOM and semicolons: what Excel expects to open a French CSV directly.
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(FAILED_FILES_CSV_HEADER)
    writer.writerows(rows)
    return output.getvalue()


def _upload_error_row(error: dict) -> list[str]:
    # Entries recorded before the destination was stored all came from Drive.
    name = error.get("destination", "drive")
    try:
        destination = DestinationRegistry.get(name)
    except ValueError:
        # No longer configured: named after its slug rather than failing the
        # CSV, and with it the mail it is attached to.
        label, reason = name, f"Fichier refusé par {name}"
    else:
        label = destination.label
        reason = destination.describe_rejection(error["error"])
    return [
        error["path"],
        posixpath.basename(error["path"]),
        f"Envoi vers {label}",
        reason,
        error["error"],
    ]


class BaseModel(models.Model):
    """
    Serves as an abstract base model for other models, ensuring that records are validated
    before saving as Django doesn't do it by default.

    Includes fields common to all models: a UUID primary key and creation/update timestamps.
    """

    id = models.UUIDField(
        verbose_name=_("id"),
        help_text=_("primary key for the record as UUID"),
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    created_at = models.DateTimeField(
        verbose_name=_("created on"),
        help_text=_("date and time at which a record was created"),
        auto_now_add=True,
        editable=False,
    )
    updated_at = models.DateTimeField(
        verbose_name=_("updated on"),
        help_text=_("date and time at which a record was last updated"),
        auto_now=True,
        editable=False,
    )

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        """Call `full_clean` before saving."""
        self.full_clean()
        super().save(*args, **kwargs)


class Organization(BaseModel):
    """A source organization and the users who administer it.

    Rows come from the source backend, or are created by hand in the Django admin.
    """

    source_id = models.CharField(
        max_length=256,
        unique=True,
        help_text=_(
            "Primary identifier of the organization on the source platform, "
            "exposed as id by the admin API."
        ),
    )
    portal_id = models.CharField(
        max_length=256,
        unique=True,
        null=True,
        blank=True,
        help_text=_(
            "Optional second identifier when the source has two namespaces "
            "(numeric portal vs GED uuid). Empty when only source_id is known."
        ),
    )
    name = models.CharField(max_length=256)
    last_sync = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When this organization's data was last refreshed from the source."
        ),
    )
    admins = models.ManyToManyField(
        "User",
        blank=True,
        related_name="administered_organizations",
        help_text=_("Users allowed to report on this organization's workspaces."),
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @classmethod
    def from_external_id(cls, external_id: str, name: str, *, from_portal: bool):
        """Return the organization for this id, creating it when missing.

        Looks up source_id, then portal_id. The two namespaces are distinct
        (portal numeric id vs GED uuid); a row is reused only when the strings
        happen to be equal. A different id stays a second row. An empty name
        does not replace a stored one.

        `from_portal` says the id is a portal id: a new row also stores it as
        portal_id, and a stored row without one gets it. A GED id is never
        written to portal_id, where it would block the real portal id.

        Two syncs can create the same organization at once: the loser of the
        unique constraint reads the row the winner stored.
        """
        organization = cls._find_by_external_id(external_id)
        if organization is None:
            try:
                with transaction.atomic():
                    return cls.objects.create(
                        source_id=external_id,
                        name=name or external_id,
                        portal_id=external_id if from_portal else None,
                    )
            except (IntegrityError, ValidationError):
                organization = cls._find_by_external_id(external_id)
                if organization is None:
                    raise
        changed = False
        if from_portal and not organization.portal_id:
            organization.portal_id = external_id
            changed = True
        if name and organization.name != name:
            organization.name = name
            changed = True
        if changed:
            organization.save()
        return organization

    @classmethod
    def _find_by_external_id(cls, external_id: str):
        """The row whose source_id, else portal_id, is `external_id`."""
        organization = cls.objects.filter(source_id=external_id).first()
        if organization is None:
            organization = cls.objects.filter(portal_id=external_id).first()
        return organization


class Workspace(BaseModel):
    class Status(models.TextChoices):
        NONE = "NONE"
        PENDING = "PENDING"
        FAILURE = "FAILURE"
        SUCCESS = "SUCCESS"

    source_id = models.CharField(
        help_text=_("id of the workspace on the source platform"),
        unique=True,
        default="",
    )
    source_type = models.CharField(
        help_text=_("source backend type, e.g. 'osmose', 'filesystem'"),
        default="",
    )
    portal_id = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text=_(
            "Numeric identifier of this workspace on the Resana portal. "
            "Empty when only the GED uuid is known."
        ),
    )
    is_source_locked = models.BooleanField(
        default=False,
        help_text=_("Whether the source currently reports this workspace as locked."),
    )

    migration_user = models.ForeignKey("User", models.SET_NULL, blank=True, null=True)

    organization = models.ForeignKey(
        "Organization",
        models.PROTECT,
        blank=True,
        null=True,
        related_name="workspaces",
        help_text=_(
            "Organization this workspace belongs to. Personal spaces stay empty."
        ),
    )

    title = models.CharField()

    # Do not edit this field directly. Use set_destination_status instead.
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.NONE,
    )

    # Keys are destination names (e.g. "archive", "resana", "drive").
    # Do not edit this field directly. Use set_destination_status instead.
    destination_statuses = models.JSONField(default=dict, blank=True)

    # Arbitrary per-destination metadata (IDs, job IDs, file counts, etc.).
    destination_metadata = models.JSONField(default=dict, blank=True)

    # Workspace members. Filled from the source during org sync and again
    # during prepare_export(). Each entry: {"name": str, "firstName": str, "email": str}
    members = models.JSONField(default=list, blank=True)

    # Set by the export task when MIGRATION_FILE_LIMIT_PER_WORKSPACE truncated
    # this workspace's file tree (i.e. it had more files than the configured limit).
    is_truncated = models.BooleanField(default=False)

    # When enabled, the export task records the per-file path of every source
    # file (source, local disk, destination) in ExtraTaskInfo.integrity_report.
    # None: follow the FILE_INTEGRITY_TRACKING feature flag.
    # True/False: explicit per-workspace override, takes precedence over the flag.
    is_file_integrity_tracked = models.BooleanField(null=True, blank=True, default=None)

    # Source-side lock/permission bookkeeping recorded during migration (e.g. whether
    # *we* locked the workspace ourselves, which folders *we* granted access to).
    # finalize_export reverses the workspace lock; folder grants stay in place (#215).
    # Kept separate from destination_metadata, which is keyed by destination and
    # owned by destination backends.
    source_lock_state = models.JSONField(default=dict, blank=True)

    # Files that FolderCreator failed to download from the source backend.
    # Each entry: {"id": str, "name": str, "path": str, "error": str}, where "id"
    # is the source file id and "path" is relative to the workspace root (see
    # FolderCreator.get_workspace_path). Set by the export task.
    download_errors = models.JSONField(default=list, blank=True)

    # Files the destinations refused during the last export, which skipped them.
    # Each entry: {"destination": str, "path": str, "error": str, "item_id": str
    # (optional)}, where "path" is relative to the workspace root and "error" is
    # the destination's code (see AbstractDestinationBackend.describe_rejection).
    # Entries without "destination" predate it and came from Drive.
    upload_errors = models.JSONField(default=list, blank=True)

    def get_destination_status(self, destination_name: str) -> str:
        return self.destination_statuses.get(destination_name, Workspace.Status.NONE)

    def set_destination_status(self, destination_name: str, status: str) -> None:
        self.destination_statuses[destination_name] = status
        self.sync_status()

    def get_destination_metadata(self, destination_name: str) -> dict:
        return self.destination_metadata.get(destination_name, {})

    def set_destination_metadata(self, destination_name: str, data: dict) -> None:
        self.destination_metadata[destination_name] = data

    def has_drive_folder(self) -> bool:
        """Whether a run created this workspace's root folder on Drive."""
        return bool(self.get_destination_metadata("drive").get("workspace_id"))

    def reset_for_retry(self, destination_names: list[str]) -> None:
        """Bring a failed run back to a workspace never migrated, so that the
        user can launch it again: its destinations and file errors.

        The starter is kept for support, the next launch replaces it. Only these
        fields are saved, not to overwrite what a sync changed meanwhile.
        """
        for name in destination_names:
            self.destination_statuses[name] = Workspace.Status.NONE
        self.sync_status()
        self.download_errors = []
        self.upload_errors = []
        self.save(
            update_fields=[
                "destination_statuses",
                "status",
                "download_errors",
                "upload_errors",
            ]
        )

    def reset_migration_errors(self) -> None:
        """Clear the file errors of a previous run, so its mails do not report them."""
        self.download_errors = []
        self.upload_errors = []
        self.save(update_fields=["download_errors", "upload_errors"])

    def get_failed_files_csv(self, source_label: str) -> str | None:
        """The CSV of the files the migration could not migrate, or None."""
        return failed_files_csv(self.download_errors, self.upload_errors, source_label)

    def current_migration_run(self):
        """Return the run the workspace API displays, or None.

        The run in progress, else the latest run not cleared (see
        MigrationRunQuerySet.by_relevance). Uses the runs prefetched by
        prefetch_migration_runs_by_relevance() when present, so a list of
        workspaces costs one query for all of their runs.
        """
        prefetched = getattr(self, RUNS_BY_RELEVANCE_ATTR, None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return self._runs_by_relevance().first()

    def resumable_run(self, user):
        """The failed Drive run user may resume (see MigrationRun.resumed_from),
        or None.

        Only the run the API displays, and only by its user: the Drive folder
        of a failed run is not shared with the other users yet.
        """
        run = self.current_migration_run()
        if (
            run is None
            or run.status != MigrationRun.Status.FAILURE
            or run.destination != Token.Backend.DRIVE
            or run.user_id != user.id
        ):
            return None
        return run

    def latest_migration_runs(self) -> dict:
        """The most relevant run of each destination, keyed by destination.

        Same order and prefetch as current_migration_run. Runs copied without
        a destination are left out.
        """
        runs = getattr(self, RUNS_BY_RELEVANCE_ATTR, None)
        if runs is None:
            runs = self._runs_by_relevance().exclude(destination="")
        latest = {}
        for run in runs:
            if run.destination:
                latest.setdefault(run.destination, run)
        return latest

    def latest_migration_run(self, destination: str):
        """The most relevant run towards destination, or None.

        Reads the prefetch of current_migration_run when there is one.
        """
        return self.latest_migration_runs().get(destination)

    def _runs_by_relevance(self):
        return MigrationRun.objects.filter(workspace=self).by_relevance()

    # The values below show the runs the way the workspace API showed the
    # run columns of Workspace, which they replace.

    @property
    def run_destination_statuses(self) -> dict:
        return {
            destination: run.workspace_status
            for destination, run in self.latest_migration_runs().items()
        }

    @property
    def run_status(self) -> str:
        """The status of the run the API displays, the one the workspace list
        is sorted on (see current_migration_run)."""
        run = self.current_migration_run()
        return run.workspace_status if run else self.Status.NONE

    @property
    def run_destination_metadata(self) -> dict:
        return {
            destination: run.destination_metadata
            for destination, run in self.latest_migration_runs().items()
        }

    @property
    def run_is_truncated(self) -> bool:
        return any(run.is_truncated for run in self.latest_migration_runs().values())

    def sync_status(self):
        self.status = self.compute_status()

    def compute_status(self) -> str:
        """Generic version — works with any number of destinations."""
        statuses = list(self.destination_statuses.values())
        if not statuses or all(s == self.Status.NONE for s in statuses):
            return self.Status.NONE
        if any(s == self.Status.PENDING for s in statuses):
            return self.Status.PENDING
        if any(s == self.Status.FAILURE for s in statuses):
            return self.Status.FAILURE
        return self.Status.SUCCESS


class TokenQuerySet(models.QuerySet):
    """Queries on stored credentials."""

    def latest_for(self, user, backend: str):
        """The credential of user's last login on backend, or None."""
        return self.filter(user=user, backend=backend).order_by("-created_at").first()


class Token(BaseModel):
    """A user credential on one platform.

    The side it is used on (source or destination) belongs to the run that
    uses it, not to the credential: one Resana connection serves both sides
    from a single row, so refreshing it never invalidates a copy.

    Each login stores a new row, and refreshing it rewrites that row: the rows
    of a user and a backend are the history of their logins, the latest one
    being the credential in use. A run keeps using the row it started with.
    Platform-specific values belong in extra_info. This model does not name
    them.

    Secrets are stored encrypted: access_token, refresh_token and the secret
    values of extra_info hold core.encryption.encrypt_token ciphertext, never
    the plain value. Read them through decrypt_token.
    """

    class Backend(models.TextChoices):
        """Platforms that hold user credentials."""

        DRIVE = "drive", _("Drive")
        DRIVE_EXCHANGED = "drive_exchanged", _("Drive (exchanged)")
        RESANA = "resana", _("Resana")

    user = models.ForeignKey(
        "User",
        on_delete=models.CASCADE,
        related_name="tokens",
    )
    backend = models.CharField(
        max_length=64,
        choices=Backend.choices,
        help_text=_("Platform this credential belongs to."),
    )
    access_token = models.TextField(
        blank=True,
        default="",
        help_text=_("Encrypted with core.encryption.encrypt_token."),
    )
    refresh_token = models.TextField(
        blank=True,
        default="",
        help_text=_("Encrypted with core.encryption.encrypt_token."),
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Expiry datetime of the stored access token."),
    )
    extra_info = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Platform-specific values. Secrets are encrypted with "
            "core.encryption.encrypt_token."
        ),
    )

    objects = TokenQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(
                fields=["user", "backend", "-created_at"],
                name="token_user_backend_idx",
            )
        ]

    def __str__(self):
        return f"{self.backend} token for user {self.user_id}"


class MigrationRunQuerySet(models.QuerySet):
    """Queries on migration runs."""

    def in_progress(self):
        return self.filter(status__in=MigrationRun.IN_PROGRESS_STATUSES)

    def succeeded(self):
        return self.filter(status=MigrationRun.Status.SUCCESS)

    def by_relevance(self):
        """The runs worth showing, the most relevant first.

        Cleared runs are left out. The run in progress comes first (there is
        at most one per workspace), then the other runs, latest first. The
        first row of a workspace is the one its API displays.
        """
        return (
            self.exclude(status=MigrationRun.Status.CLEARED)
            .annotate(
                relevance=models.Case(
                    models.When(status__in=MigrationRun.IN_PROGRESS_STATUSES, then=0),
                    default=1,
                )
            )
            .order_by("relevance", "-created_at")
        )


class MigrationRun(BaseModel):
    """One migration attempt of a workspace, towards a single destination.

    The migration process sets the status: PENDING until it picks the run
    up, PROCESSING while it migrates, then SUCCESS or FAILURE. No finer
    steps: the migration is moving from downloading everything then uploading
    to a per-file process. CLEARED hides a run from the workspace and keeps
    it as history.
    """

    class Status(models.TextChoices):
        PENDING = "PENDING"
        PROCESSING = "PROCESSING"
        SUCCESS = "SUCCESS"
        FAILURE = "FAILURE"
        CLEARED = "CLEARED"

    # Statuses of a run not finished yet: at most one per workspace.
    IN_PROGRESS_STATUSES = RUN_IN_PROGRESS_STATUSES

    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="migration_runs",
    )
    # Who started this run. Replaces Workspace.migration_user, which only keeps
    # the last one and goes away with the other run columns of Workspace.
    user = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="migration_runs",
    )

    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
    )
    destination = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=_(
            "Name of the destination backend, e.g. 'drive'. Empty for runs "
            "copied from before MigrationRun whose destination was not stored."
        ),
    )

    # Destination metadata of this run (IDs, job IDs, file counts, etc.).
    destination_metadata = models.JSONField(default=dict, blank=True)

    # Set by the export task when MIGRATION_FILE_LIMIT_PER_WORKSPACE truncated
    # this workspace's file tree (i.e. it had more files than the configured limit).
    is_truncated = models.BooleanField(default=False)

    # Files that FolderCreator failed to download from the source backend.
    # Each entry: {"id": str, "name": str, "path": str, "error": str}, where "id"
    # is the source file id and "path" is relative to the workspace root (see
    # FolderCreator.get_workspace_path). Set by the export task.
    download_errors = models.JSONField(default=list, blank=True)

    # Files the destination refused during this run, which skipped them.
    # Each entry: {"destination": str, "path": str, "error": str, "item_id": str
    # (optional)}, where "path" is relative to the workspace root and "error" is
    # the destination's code (see AbstractDestinationBackend.describe_rejection).
    upload_errors = models.JSONField(default=list, blank=True)

    source_token = models.ForeignKey(
        Token,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="source_migration_runs",
    )
    destination_token = models.ForeignKey(
        Token,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="destination_migration_runs",
    )
    # The failed run this one resumes: its migrated items are not sent again.
    resumed_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="resumptions",
    )

    objects = MigrationRunQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace"],
                condition=models.Q(status__in=RUN_IN_PROGRESS_STATUSES),
                name="uniq_migration_run_in_progress",
                violation_error_message=_(
                    "A migration of this workspace is already in progress."
                ),
            ),
        ]
        indexes = [
            models.Index(
                fields=["workspace", "created_at"],
                name="migration_run_ws_created_idx",
            )
        ]

    def __str__(self):
        return f"{self.status} migration run of {self.workspace_id}"

    def clean(self):
        """A run resumes a failed run of its own workspace and destination."""
        resumed = self.resumed_from
        if resumed is None:
            return
        if (resumed.workspace_id, resumed.destination) != (
            self.workspace_id,
            self.destination,
        ):
            raise ValidationError(
                _("A run resumes a run of its workspace and destination."),
                code="resumed_from_mismatch",
            )
        # Only on creation: the resumed run may be cleared afterwards.
        if self._state.adding and resumed.status != self.Status.FAILURE:
            raise ValidationError(
                _("Only a failed run can be resumed."), code="resumed_from_not_failed"
            )

    # Without its own credential, an unsaved empty Token stands for it: nothing
    # is stored, so the run fails as with an expired token, and never falls
    # back on another login of the user.
    def resana_credential(self) -> Token:
        """The Resana credential the run reads its source with."""
        return self.source_token or Token(user=self.user, backend=Token.Backend.RESANA)

    def drive_credential(self) -> Token:
        """The Drive credential the run writes its destination with."""
        return self.destination_token or Token(
            user=self.user, backend=Token.Backend.DRIVE
        )

    def set_status(self, status: str) -> None:
        """Save a new status of this run, and nothing else."""
        self.status = status
        self.save(update_fields=["status", "updated_at"])

    def mark_processing(self) -> bool:
        """Switch this run from PENDING to PROCESSING, as its export starts.

        False, and nothing changed, when the run is no longer PENDING: cleared,
        or already started, while its task waited in the queue.
        """
        started = MigrationRun.objects.filter(
            id=self.id, status=self.Status.PENDING
        ).update(status=self.Status.PROCESSING, updated_at=timezone.now())
        if started:
            self.status = self.Status.PROCESSING
        return bool(started)

    def finish(self, status: str) -> bool:
        """Save the outcome of this run, SUCCESS or FAILURE, if it is still in
        progress.

        False, and nothing changed, when the run left its progress meanwhile:
        a run cleared while its export ran stays cleared.
        """
        if status not in (self.Status.SUCCESS, self.Status.FAILURE):
            raise ValueError(f"A run finishes as SUCCESS or FAILURE, not {status}")
        return self._leave_progress(status)

    def clear_in_progress(self) -> bool:
        """Clear this run if it is still in progress, as finish() does.

        False, and nothing changed, when it was finished or cleared meanwhile.
        """
        return self._leave_progress(self.Status.CLEARED)

    def _leave_progress(self, status: str) -> bool:
        left = MigrationRun.objects.filter(
            id=self.id, status__in=self.IN_PROGRESS_STATUSES
        ).update(status=status, updated_at=timezone.now())
        if left:
            self.status = status
        else:
            # Cleared meanwhile, or already finished (e.g. a task failing after
            # its destination succeeded): nothing to save.
            struct_logger.info(
                "migration_run_outcome_not_saved",
                migration_run_id=str(self.id),
                workspace_id=str(self.workspace_id),
                status=status,
            )
        return bool(left)

    @property
    def workspace_status(self) -> str:
        """This run's status as the workspace API names it (Workspace.Status)."""
        if self.status in self.IN_PROGRESS_STATUSES:
            return Workspace.Status.PENDING
        if self.status == self.Status.CLEARED:
            return Workspace.Status.NONE
        return self.status

    def clear(self) -> None:
        """Hide this run from the workspace, whatever its outcome.

        A cleared run is kept as history.
        """
        self.set_status(self.Status.CLEARED)

    def resumed_runs(self) -> list["MigrationRun"]:
        """The runs this one resumes, the latest first."""
        runs = []
        run = self.resumed_from
        while run is not None:
            runs.append(run)
            run = run.resumed_from
        return runs

    def resumed_items(self):
        """The items the runs this one resumes migrated: not sent again."""
        return MigratedItem.objects.filter(
            run__in=self.resumed_runs(), status=MigratedItem.Status.MIGRATED
        )

    def get_failed_files_csv(self, source_label: str) -> str | None:
        """The CSV of the files this run could not migrate, or None."""
        return failed_files_csv(self.download_errors, self.upload_errors, source_label)


class MigratedItem(BaseModel):
    """A folder or file a run created on its destination, so that a run
    resuming it does not send it again.

    A file is CREATED once its item is requested, MIGRATED once its upload
    ended: a resumption deletes a CREATED file from the destination and sends
    it again. A folder is MIGRATED as soon as it is created.
    """

    class Kind(models.TextChoices):
        FOLDER = "folder"
        FILE = "file"

    class Status(models.TextChoices):
        CREATED = "CREATED"
        MIGRATED = "MIGRATED"

    run = models.ForeignKey(
        MigrationRun,
        on_delete=models.CASCADE,
        related_name="migrated_items",
    )
    path = models.TextField(
        help_text=_("Path relative to the workspace root."),
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    item_id = models.CharField(
        max_length=255,
        help_text=_("Id of the item on the destination."),
    )
    # A local path changes between runs (an item renamed at the source, or
    # made unique by ensure_file_uniqueness): a resumption finds its items by
    # their source id.
    source_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=_("Id of the item on the source, empty if it has none."),
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.CREATED,
    )

    class Meta:
        constraints = [
            # On a hash: a B-tree entry holds ~2700 bytes, less than a deep path.
            # shortcut: no ON CONFLICT upsert on an expression, write with
            # update_or_create; add a path_hash field if bulk upserts are needed.
            models.UniqueConstraint(
                "run", MD5("path"), name="uniq_migrated_item_run_path"
            ),
        ]

    def __str__(self):
        return f"{self.status} {self.kind} {self.item_id} of run {self.run_id}"


def prefetch_migration_runs_by_relevance(*related):
    """Prefetch for a Workspace queryset, read by current_migration_run.

    Workspace.objects.prefetch_related(prefetch_migration_runs_by_relevance())

    related are the relations of the runs to load with them (select_related).
    """
    return models.Prefetch(
        "migration_runs",
        queryset=MigrationRun.objects.by_relevance().select_related(*related),
        to_attr=RUNS_BY_RELEVANCE_ATTR,
    )


def outer_runs_by_relevance(destination: str | None = None):
    """The runs of the outer Workspace of a subquery, the most relevant first
    (see current_migration_run), towards destination if given."""
    runs = MigrationRun.objects.filter(workspace=models.OuterRef("pk"))
    if destination:
        runs = runs.filter(destination=destination)
    return runs.by_relevance()


def current_run_status(destination: str | None = None):
    """The status current_migration_run shows (MigrationRun.workspace_status),
    or that of the latest run towards destination if given, NONE without one,
    as an expression on a Workspace queryset (to sort or filter on)."""
    # by_relevance leaves the cleared runs out: only the runs in progress
    # are named otherwise than their own status.
    shown_status = models.Case(
        models.When(
            status__in=MigrationRun.IN_PROGRESS_STATUSES,
            then=models.Value(Workspace.Status.PENDING),
        ),
        default=models.F("status"),
        output_field=models.CharField(),
    )
    return Coalesce(
        models.Subquery(
            outer_runs_by_relevance(destination)
            .annotate(shown_status=shown_status)
            .values("shown_status")[:1]
        ),
        models.Value(Workspace.Status.NONE),
    )


class ExtraTaskInfo(models.Model):
    task_result = models.OneToOneField(
        TaskResult,
        on_delete=models.CASCADE,
    )

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)

    # SET_NULL: deleting a run must not delete the task history and its
    # integrity report.
    migration_run = models.ForeignKey(
        "MigrationRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="task_infos",
    )

    # Should not be null, but we need to allow it for the initial migration.
    user = models.ForeignKey("User", on_delete=models.CASCADE, null=True, blank=True)

    # Per-file integrity listing of this run, built by core.processing.integrity
    # when the workspace has is_file_integrity_tracked enabled.
    integrity_report = models.JSONField(default=dict, blank=True)

    # False when a file was lost for a reason nothing else accounts for.
    # None when the integrity check did not run for this task.
    # Written together with has_integrity_check_passed until every worker
    # uses the new column, then this one is removed (#126).
    integrity_check_passed = models.BooleanField(null=True, blank=True)
    has_integrity_check_passed = models.BooleanField(null=True, blank=True)

    # request_id that django_structlog binds to the logs of the web request
    # that launched the run and of its task: searching it finds those logs.
    request_id = models.CharField(max_length=255, blank=True, default="")

    def __str__(self):
        return f"TaskResult {self.task_result.task_id} for {self.workspace.source_id} "


class User(AbstractBaseUser, BaseModel, auth_models.PermissionsMixin):
    """User model to work with OIDC only authentication."""

    sub_validator = validators.RegexValidator(
        regex=r"^[\w.@+-]+\Z",
        message=_(
            "Enter a valid sub. This value may contain only letters, "
            "numbers, and @/./+/-/_ characters."
        ),
    )

    sub = models.CharField(
        _("sub"),
        help_text=_(
            "Required. 255 characters or fewer. Letters, numbers, and @/./+/-/_ characters only."
        ),
        max_length=255,
        unique=True,
        validators=[sub_validator],
        blank=True,
        null=True,
    )
    email = models.EmailField(_("identity email address"), blank=True, null=True)

    # Unlike the "email" field which stores the email coming from the OIDC token, this field
    # stores the email used by staff users to login to the admin site
    admin_email = models.EmailField(
        _("admin email address"), unique=True, blank=True, null=True
    )

    language = models.CharField(
        max_length=10,
        choices=lazy(lambda: settings.LANGUAGES, tuple)(),
        default=settings.LANGUAGE_CODE,
        verbose_name=_("language"),
        help_text=_("The language in which the user wants to see the interface."),
    )
    timezone = TimeZoneField(
        choices_display="WITH_GMT_OFFSET",
        use_pytz=False,
        default=settings.TIME_ZONE,
        help_text=_("The timezone in which the user wants to see times."),
    )
    is_device = models.BooleanField(
        _("device"),
        default=False,
        help_text=_("Whether the user is a device or a real user."),
    )
    is_staff = models.BooleanField(
        _("staff status"),
        default=False,
        help_text=_("Whether the user can log into this admin site."),
    )
    is_active = models.BooleanField(
        _("active"),
        default=True,
        help_text=_(
            "Whether this user should be treated as active. "
            "Unselect this instead of deleting accounts."
        ),
    )

    workspaces = models.ManyToManyField(Workspace)

    # OIDC tokens stored for async Celery tasks (e.g. Drive migration with user token auth).
    # These are refreshed at each login and updated during token refresh.
    oidc_access_token = models.TextField(blank=True, default="")
    oidc_refresh_token = models.TextField(blank=True, default="")
    oidc_token_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Expiry datetime of the stored OIDC access token."),
    )

    # Drive token exchanged with Menshen for the ProConnect access token when a
    # migration starts (DRIVE_AUTH_MODE=user_exchanged_token). Kept apart from
    # the OIDC tokens, which each login overwrites.
    drive_exchanged_token = models.TextField(blank=True, default="")
    drive_exchanged_token_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Expiry datetime of the stored Drive exchanged token."),
    )

    # Resana tokens stored for async Celery tasks (source Resana migration).
    # Populated via the /api/v1.0/resana/auth/connect + callback endpoints
    # (resana-migrator Keycloak client, PKCE flow).
    # resana_refresh_token holds the Keycloak *offline* token (48h max / 1h
    # idle), used to renew the bridge session without user interaction.
    # resana_access_token holds the bridge's interstis_access (bearer for the
    # GED API v1), short-lived and recreated on each refresh via the bridge.
    resana_access_token = models.TextField(blank=True, default="")
    resana_refresh_token = models.TextField(blank=True, default="")
    resana_token_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Expiry datetime of the stored Resana access token."),
    )
    # PHPSESSID and CSRF token for the legacy portal routes, also returned by
    # the bridge alongside interstis_access.
    resana_session_id = models.TextField(blank=True, default="")
    resana_csrf_token = models.TextField(blank=True, default="")

    objects = auth_models.UserManager()

    USERNAME_FIELD = "admin_email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "main_user"
        verbose_name = _("user")
        verbose_name_plural = _("users")

    def __str__(self):
        return self.email or self.admin_email or str(self.id)

    def get_administered_organization(self, source_id: str) -> Organization | None:
        """Return the organization with this source_id if self is one of its admins."""
        return self.administered_organizations.filter(source_id=source_id).first()

    def administers(self, organization: Organization | None) -> bool:
        """True when self is one of the admins of `organization`."""
        if organization is None:
            return False
        return self.administered_organizations.filter(pk=organization.pk).exists()


class FeatureFlag(models.Model):
    class Name(models.TextChoices):
        ALLOW_NEW_TASKS = "allow-new-tasks"
        READ_ONLY_MODE = "read-only-mode"
        AUTO_VALIDATE_NEW_USERS = "auto-validate-new-users"
        FILE_INTEGRITY_TRACKING = "file-integrity-tracking"
        ADMIN_REPORTING = "admin-reporting"
        RESUME_FAILED_MIGRATIONS = "resume-failed-migrations"

    name = models.CharField(
        max_length=32,
        choices=Name.choices,
        unique=True,
    )

    is_active = models.BooleanField(default=False)

    users = models.ManyToManyField(
        User,
        blank=True,
        related_name="feature_flags",
        help_text=_(
            "Users the flag is on for, even when it is not active. "
            "Only allow-new-tasks and read-only-mode read this list."
        ),
    )

    def __str__(self):
        return self.name

    @classmethod
    def values_for(cls, user=None) -> dict[str, bool]:
        """Every flag's value for `user`, in one query.

        A flag is on when it is active, or when `user` is in `users`.
        A missing row means on.
        """
        listed = cls.users.through.objects.filter(
            featureflag=OuterRef("pk"), user_id=getattr(user, "pk", None)
        )
        values = dict.fromkeys(cls.Name.values, True)
        for row in cls.objects.annotate(is_listed=Exists(listed)):
            values[row.name] = row.is_active or row.is_listed
            if row.is_listed and not row.is_active:
                struct_logger.debug(
                    "feature_flag_enabled_for_user",
                    flag=row.name,
                    user_id=str(user.pk),
                )
        return values


class ResanaEmailMapping(models.Model):
    domain = models.CharField(max_length=256, unique=True)

    resana_organization_name = models.CharField(
        max_length=256,
    )

    resana_organization_uuid = models.CharField(
        max_length=256,
    )

    def __str__(self):
        return (
            self.domain
            + " -> "
            + self.resana_organization_name
            + "("
            + self.resana_organization_uuid
            + ")"
        )
