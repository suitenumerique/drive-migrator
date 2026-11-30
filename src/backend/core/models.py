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
from django.core import mail, validators
from django.db import models, transaction
from django.utils import timezone
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _

from django_celery_results.models import TaskResult
from timezone_field import TimeZoneField

from core.backends.destination import DestinationRegistry

logger = getLogger(__name__)


# pylint: disable-next=fixme
# TODO: French only until the backend ships translations (.po), then switch
# these texts to English msgids wrapped in gettext.
FAILED_FILES_CSV_HEADER = ["Chemin", "Nom du fichier", "Étape", "Motif", "Code"]

DOWNLOAD_FAILED_CODE = "download_failed"

# Attribute filled by prefetch_displayed_migration_runs.
DISPLAYED_RUNS_ATTR = "displayed_migration_runs"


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

    migration_user = models.ForeignKey("User", models.SET_NULL, blank=True, null=True)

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

    # Workspace members populated by the source backend during prepare_export().
    # Each entry: {"name": str, "firstName": str, "email": str}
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

    def reset_migration_errors(self) -> None:
        """Clear the file errors of a previous run, so its mails do not report them."""
        self.download_errors = []
        self.upload_errors = []
        self.save(update_fields=["download_errors", "upload_errors"])

    def get_failed_files_csv(self, source_label: str) -> str | None:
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
            for error in self.download_errors
        ] + [self._upload_error_row(error) for error in self.upload_errors]
        if not rows:
            return None

        # BOM and semicolons: what Excel expects to open a French CSV directly.
        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output, delimiter=";")
        writer.writerow(FAILED_FILES_CSV_HEADER)
        writer.writerows(rows)
        return output.getvalue()

    @staticmethod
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

    def current_migration_run(self):
        """Return the run the workspace API displays, or None.

        See MigrationRunQuerySet.displayed. Uses the runs prefetched by
        prefetch_displayed_migration_runs() when present, so a list of
        workspaces costs one query for all of their runs.
        """
        prefetched = getattr(self, DISPLAYED_RUNS_ATTR, None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return MigrationRun.objects.filter(workspace=self).displayed().first()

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


class Token(BaseModel):
    """A user credential on one platform.

    The side it is used on (source or destination) belongs to the run that
    uses it, not to the credential: one Resana connection serves both sides
    from a single row, so refreshing it never invalidates a copy.

    Several rows may share the same user and backend: a login may rewrite
    one row, and another credential may be stored beside it. Platform-specific
    values belong in extra_info. This model does not name them.

    Secrets are stored encrypted: access_token, refresh_token and the secret
    values of extra_info hold core.encryption.encrypt_token ciphertext, never
    the plain value. Read them through decrypt_token.
    """

    user = models.ForeignKey(
        "User",
        on_delete=models.CASCADE,
        related_name="tokens",
    )
    backend = models.CharField(
        max_length=64,
        help_text=_("Slug of the platform this credential belongs to."),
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

    class Meta:
        indexes = [
            models.Index(
                fields=["user", "backend", "-created_at"],
                name="token_user_backend_idx",
            )
        ]

    def __str__(self):
        return f"{self.backend} token for {self.user_id}"


class MigrationRunQuerySet(models.QuerySet):
    """Queries on migration runs."""

    def pending(self):
        return self.filter(status=MigrationRun.Status.PENDING)

    def succeeded(self):
        return self.filter(status=MigrationRun.Status.SUCCESS)

    def displayed(self):
        """The runs the workspace API may display, the one to show first.

        A run in progress, else the succeeded run, else the latest run when
        it failed. A cleared run, or a failure followed by a newer run, is
        never displayed. The constraints leave at most one run per priority
        and workspace, so the first row of a workspace is the one to show.
        """
        status = MigrationRun.Status
        newer = MigrationRun.objects.filter(
            workspace=models.OuterRef("workspace"),
            created_at__gt=models.OuterRef("created_at"),
        )
        return (
            self.filter(
                models.Q(status__in=[status.PENDING, status.SUCCESS])
                | (models.Q(status=status.FAILURE) & ~models.Exists(newer))
            )
            .annotate(
                display_priority=models.Case(
                    models.When(status=status.PENDING, then=0),
                    models.When(status=status.SUCCESS, then=1),
                    default=2,
                )
            )
            .order_by("display_priority")
        )


class MigrationRun(BaseModel):
    """One migration attempt of a workspace."""

    class Status(models.TextChoices):
        PENDING = "PENDING"
        SUCCESS = "SUCCESS"
        FAILURE = "FAILURE"
        CLEARED = "CLEARED"

    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="migration_runs",
    )
    user = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="migration_runs",
    )

    # Do not edit this field directly. Use start, set_destination_status
    # and clear instead.
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
    )

    # Keys are destination names (e.g. "archive", "resana", "drive").
    # Do not edit this field directly. Use set_destination_status instead.
    destination_statuses = models.JSONField(default=dict, blank=True)

    # Arbitrary per-destination metadata (IDs, job IDs, file counts, etc.).
    destination_metadata = models.JSONField(default=dict, blank=True)

    # Workspace members populated by the source backend during prepare_export().
    # Each entry: {"name": str, "firstName": str, "email": str}
    members = models.JSONField(default=list, blank=True)

    # Set by the export task when MIGRATION_FILE_LIMIT_PER_WORKSPACE truncated
    # this workspace's file tree (i.e. it had more files than the configured limit).
    is_truncated = models.BooleanField(default=False)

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

    source_token = models.ForeignKey(
        Token,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="source_migration_runs",
    )
    destination_tokens = models.ManyToManyField(
        Token,
        blank=True,
        related_name="destination_migration_runs",
    )

    objects = MigrationRunQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace"],
                condition=models.Q(status="SUCCESS"),
                name="uniq_migration_run_success",
            ),
            models.UniqueConstraint(
                fields=["workspace"],
                condition=models.Q(status="PENDING"),
                name="uniq_migration_run_pending",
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

    @classmethod
    def start(cls, workspace, user=None, destinations=()):
        """Create the PENDING run of a workspace and clear its succeeded run.

        Only one SUCCESS run may exist per workspace: without clearing the
        previous one, the new run could never be saved as SUCCESS. Clearing
        it now, as Workspace did by overwriting its columns, also lets a
        failed retry be displayed instead of the older success.

        When a run is already PENDING, nothing is cleared and this raises
        ValidationError, or IntegrityError when two starts race past the
        validation: callers must handle both.
        """
        with transaction.atomic():
            cls.objects.succeeded().filter(workspace=workspace).update(
                status=cls.Status.CLEARED, updated_at=timezone.now()
            )
            return cls.objects.create(
                workspace=workspace,
                user=user,
                status=cls.Status.PENDING,
                destination_statuses={
                    name: cls.Status.PENDING for name in destinations
                },
            )

    def clear(self) -> None:
        """Hide this run from the workspace, whatever its outcome.

        A cleared run is kept as history and is never recomputed.
        """
        self.status = self.Status.CLEARED
        self.save(update_fields=["status", "updated_at"])

    def get_destination_status(self, destination_name: str) -> str:
        return self.destination_statuses.get(destination_name, Workspace.Status.NONE)

    def set_destination_status(self, destination_name: str, status: str) -> None:
        self.destination_statuses[destination_name] = status
        self.sync_status()

    def get_destination_metadata(self, destination_name: str) -> dict:
        return self.destination_metadata.get(destination_name, {})

    def set_destination_metadata(self, destination_name: str, data: dict) -> None:
        self.destination_metadata[destination_name] = data

    def reset_migration_errors(self) -> None:
        """Clear the file errors of a previous run, so its mails do not report them."""
        self.download_errors = []
        self.upload_errors = []
        self.save(update_fields=["download_errors", "upload_errors"])

    def get_failed_files_csv(self, source_label: str) -> str | None:
        """Return the CSV of the files this run could not migrate, attached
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
            for error in self.download_errors
        ] + [self._upload_error_row(error) for error in self.upload_errors]
        if not rows:
            return None

        # BOM and semicolons: what Excel expects to open a French CSV directly.
        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output, delimiter=";")
        writer.writerow(FAILED_FILES_CSV_HEADER)
        writer.writerows(rows)
        return output.getvalue()

    @staticmethod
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

    def sync_status(self):
        """Recompute status from the destinations.

        A cleared run stays cleared, so a late destination update cannot
        make it the succeeded run again.
        """
        if self.status == self.Status.CLEARED:
            return
        self.status = self.compute_status()

    def compute_status(self) -> str:
        """Roll the destination statuses up. Never returns CLEARED.

        A run with no destination reported yet, or with one still NONE, is
        not finished: it stays PENDING rather than passing as a success.
        """
        statuses = list(self.destination_statuses.values())
        if not statuses or any(
            status in (self.Status.PENDING, Workspace.Status.NONE)
            for status in statuses
        ):
            return self.Status.PENDING
        if any(status == self.Status.FAILURE for status in statuses):
            return self.Status.FAILURE
        return self.Status.SUCCESS


def prefetch_displayed_migration_runs():
    """Prefetch for a Workspace queryset, read by current_migration_run.

    Workspace.objects.prefetch_related(prefetch_displayed_migration_runs())
    """
    return models.Prefetch(
        "migration_runs",
        queryset=MigrationRun.objects.displayed(),
        to_attr=DISPLAYED_RUNS_ATTR,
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

    def email_user(self, subject, message, from_email=None, **kwargs):
        """Email this user."""
        if not self.email:
            raise ValueError("User has no email address.")
        mail.send_mail(subject, message, from_email, [self.email], **kwargs)


class FeatureFlag(models.Model):
    class Name(models.TextChoices):
        ALLOW_NEW_TASKS = "allow-new-tasks"
        READ_ONLY_MODE = "read-only-mode"
        AUTO_VALIDATE_NEW_USERS = "auto-validate-new-users"
        FILE_INTEGRITY_TRACKING = "file-integrity-tracking"

    name = models.CharField(
        max_length=32,
        choices=Name.choices,
    )

    is_active = models.BooleanField(default=False)

    def __str__(self):
        return self.name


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
