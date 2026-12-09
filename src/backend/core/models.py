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
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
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
        (portal numeric id vs GED uuid) and no API maps one to the other, so
        the row of the other sync is then found by its name (see
        merge_name_twin). An empty name does not replace a stored one.

        `from_portal` says the id is a portal id: a new row also stores it as
        portal_id, and a stored row without one gets it. A GED id is never
        written to portal_id, where it would block the real portal id.

        Two syncs can create the same organization at once: the loser of the
        unique constraint reads the row the winner stored.
        """
        organization = cls.find_by_external_id(external_id)
        if organization is None and name:
            # The other sync may already know it under its name: reuse that row
            # instead of creating one merge_name_twin() would delete at once.
            organization = cls._adopt_name_twin(external_id, name, from_portal)
        if organization is None:
            try:
                with transaction.atomic():
                    organization = cls.objects.create(
                        source_id=external_id,
                        name=name or external_id,
                        portal_id=external_id if from_portal else None,
                    )
            except (IntegrityError, ValidationError):
                organization = cls.find_by_external_id(external_id)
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
        if not name:
            # A name made up from the id never matches the other sync's row.
            return organization
        with transaction.atomic():
            return cls.merge_name_twin(organization)

    @classmethod
    def _adopt_name_twin(cls, external_id: str, name: str, from_portal: bool):
        """The other namespace's row named `name`, taking `external_id`, or None.

        A GED row gets the portal id below, in from_external_id. A portal row
        takes the GED id as source_id through reconcile().
        """
        twin = cls._twin_by_name(name, portal_side=not from_portal)
        if twin is None or from_portal:
            return twin
        with transaction.atomic():
            return cls.reconcile(twin, external_id)

    @classmethod
    def merge_name_twin(cls, organization):
        """Merge `organization` with the row the other sync stored under its name.

        A portal row (source_id is the portal id) and a GED row (no portal_id)
        of the same name are one organization: reconcile() keeps the GED row
        with the portal id. Nothing happens when the name is not unique on the
        other side (logged). Must run in a transaction. Returns the kept row.
        """
        if not organization.portal_id:
            portal = cls._twin_by_name(
                organization.name, portal_side=True, exclude_pk=organization.pk
            )
            if portal is None:
                return organization
            return cls.reconcile(portal, organization.source_id)
        if organization.source_id != organization.portal_id:
            return organization
        ged = cls._twin_by_name(
            organization.name, portal_side=False, exclude_pk=organization.pk
        )
        if ged is None:
            return organization
        return cls.reconcile(organization, ged.source_id)

    @classmethod
    def _twin_by_name(cls, name: str, *, portal_side: bool, exclude_pk=None):
        """The only row of the other namespace named `name`, or None."""
        rows = cls.objects.filter(name=name).exclude(pk=exclude_pk)
        if portal_side:
            rows = rows.filter(portal_id__isnull=False, source_id=models.F("portal_id"))
        else:
            rows = rows.filter(portal_id__isnull=True)
        rows = list(rows[:2])
        if len(rows) > 1:
            struct_logger.warning(
                "organization_name_twin_ambiguous",
                organization_name=name,
                portal_side=portal_side,
            )
            return None
        return rows[0] if rows else None

    @classmethod
    def reconcile(cls, portal_organization, ged_id: str, ged_name: str = ""):
        """Make `portal_organization` and the GED id `ged_id` one row.

        The portal (admin sync) and the GED (animator sync) know an
        organization by two ids, and no API maps one to the other: the two
        rows are paired by their name (merge_name_twin). The kept row has the
        GED uuid as source_id and the portal id as portal_id.

        With no row for `ged_id`, the portal row takes it as source_id.
        Otherwise the portal row is merged into the GED row: its workspaces,
        admins and last_sync move there and it is deleted. A row already
        linked to another id on either side is left as is (logged).

        Must run in a transaction. Returns the kept row.
        """
        portal_id = portal_organization.portal_id
        if not portal_id:
            return portal_organization
        portal_organization = cls._locked_portal_row(portal_organization, ged_id)
        log = struct_logger.bind(
            organization_id=str(portal_organization.pk),
            portal_id=portal_id,
            ged_id=ged_id,
        )
        source_id = portal_organization.source_id
        if source_id == ged_id or source_id != portal_id:
            if source_id != ged_id:
                log.warning(
                    "organization_reconcile_skipped",
                    reason="portal_row_has_another_ged_id",
                    source_id=source_id,
                )
            return portal_organization
        ged_organization = (
            cls.objects.select_for_update().filter(source_id=ged_id).first()
        )
        if ged_organization is None:
            portal_organization.source_id = ged_id
            portal_organization.save()
            log.info("organization_ged_id_adopted")
            return portal_organization
        if ged_organization.portal_id:
            # Equal: a concurrent sync already merged this pair.
            if ged_organization.portal_id == portal_id:
                return ged_organization
            log.warning(
                "organization_reconcile_skipped",
                reason="ged_row_has_another_portal_id",
                ged_organization_id=str(ged_organization.pk),
                ged_portal_id=ged_organization.portal_id,
            )
            return portal_organization
        moved = portal_organization.workspaces.update(organization=ged_organization)
        ged_organization.admins.add(*portal_organization.admins.all())
        last_syncs = [
            value
            for value in (ged_organization.last_sync, portal_organization.last_sync)
            if value is not None
        ]
        ged_organization.last_sync = max(last_syncs) if last_syncs else None
        ged_organization.name = (
            portal_organization.name or ged_name or ged_organization.name
        )
        portal_organization.delete()
        ged_organization.portal_id = portal_id
        ged_organization.save()
        log.info(
            "organization_merged",
            kept_organization_id=str(ged_organization.pk),
            workspaces_moved=moved,
        )
        return ged_organization

    @classmethod
    def _locked_portal_row(cls, portal_organization, ged_id: str):
        """Lock and re-read the portal row a concurrent sync may have merged."""
        locked = (
            cls.objects.select_for_update().filter(pk=portal_organization.pk).first()
        )
        if locked is not None:
            return locked
        return cls.find_by_external_id(ged_id) or cls.find_by_external_id(
            portal_organization.portal_id
        )

    @classmethod
    def find_by_external_id(cls, external_id: str):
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


class ExtraTaskInfo(models.Model):
    task_result = models.OneToOneField(
        TaskResult,
        on_delete=models.CASCADE,
    )

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)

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

    def get_administered_organization(self, source_id: str) -> Organization | None:
        """Return the organization with this id if self is one of its admins.

        The portal id is also accepted: a page opened before the organization
        was merged with its GED row still names it by the portal id.
        """
        return (
            self.administered_organizations.filter(source_id=source_id).first()
            or self.administered_organizations.filter(portal_id=source_id).first()
        )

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
