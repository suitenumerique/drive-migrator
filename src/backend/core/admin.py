"""Admin classes and registrations for core app."""

import csv
import re

from django import forms
from django.contrib import admin, messages
from django.contrib.auth import admin as auth_admin
from django.core.exceptions import PermissionDenied
from django.db.models import F, OuterRef, Subquery
from django.http import (
    Http404,
    HttpResponse,
    StreamingHttpResponse,
)
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _

import structlog
from django_celery_results.admin import TaskResultAdmin
from django_celery_results.models import TaskResult

from core.destinations.drive.drive_backend import clear_drive_tokens
from core.destinations.resana.resana_backend import ResanaBackend
from core.processing.integrity import REPORT_COLUMNS, Stage, rows_by_severity
from core.sources.resana.token_manager import ResanaTokenManager

from . import models
from .models import (
    ExtraTaskInfo,
    MigrationRun,
    Token,
    Workspace,
    current_run_status,
    outer_runs_by_relevance,
    prefetch_migration_runs_by_relevance,
)

logger = structlog.get_logger(__name__)


class TokenAdminInline(admin.TabularInline):
    """The user's logins, latest first: their dates only, never their secrets."""

    model = models.Token
    can_delete = False
    fields = ["created_at", "backend", "expires_at", "updated_at"]
    readonly_fields = fields
    ordering = ["-created_at"]
    max_num = 0


@admin.register(models.User)
class UserAdmin(auth_admin.UserAdmin):
    """Admin class for the User model"""

    inlines = [TokenAdminInline]

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "id",
                    "admin_email",
                    "password",
                )
            },
        ),
        (_("Personal info"), {"fields": ("sub", "email", "language", "timezone")}),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_device",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                ),
            },
        ),
        (_("Important dates"), {"fields": ("created_at", "updated_at")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "password1", "password2"),
            },
        ),
    )
    list_display = (
        "id",
        "sub",
        "admin_email",
        "email",
        "is_active",
        "is_staff",
        "is_superuser",
        "is_device",
        "created_at",
        "updated_at",
    )
    list_filter = ("is_staff", "is_superuser", "is_device", "is_active")
    ordering = ("is_active", "-is_superuser", "-is_staff", "-is_device", "-updated_at")
    search_fields = ("id", "sub", "admin_email", "email")
    actions = ["reset_resana_connection", "reset_drive_connection"]

    def reset_resana_connection(self, request, queryset):
        for user in queryset:
            # Every login of the user: a run may still use an older one.
            for token in user.tokens.filter(backend=Token.Backend.RESANA):
                ResanaTokenManager(user, token).clear_tokens()
        self.message_user(
            request, f"Resana connection reset for {queryset.count()} user(s)."
        )

    reset_resana_connection.short_description = "Reset Resana connection"

    def reset_drive_connection(self, request, queryset):
        for user in queryset:
            clear_drive_tokens(user)
        self.message_user(
            request, f"Drive connection reset for {queryset.count()} user(s)."
        )

    reset_drive_connection.short_description = "Reset Drive connection"

    def get_readonly_fields(self, request, obj=None):
        fields = (
            "id",
            "sub",
            "created_at",
            "updated_at",
        )
        return fields


def format_integrity_stages(stages: dict | None) -> str:
    """Render per-stage counts as "stage: count" pairs, sorted by stage."""
    if not stages:
        return "-"
    return ", ".join(f"{stage}: {count}" for stage, count in sorted(stages.items()))


# The detail page only shows the most severe rows; the CSV has them all.
INTEGRITY_FILES_DISPLAY_LIMIT = 50


def with_integrity_counts(queryset):
    """Read the report's counters from the database instead of loading the
    whole per-file listing of every run."""
    return queryset.defer("integrity_report").annotate(
        integrity_stages=F("integrity_report__summary__stages"),
        integrity_migrated=F("integrity_report__summary__migrated_files_count"),
        integrity_source=F("integrity_report__summary__source_files_count"),
    )


def format_files_migrated(obj) -> str:
    """ "migrated/source" file counts of a run annotated by with_integrity_counts."""
    if obj.integrity_migrated is None:
        return "-"
    files_migrated = f"{obj.integrity_migrated}/{obj.integrity_source}"
    # Neither migrated nor lost: Drive has not finished analyzing them yet.
    analyzing = (obj.integrity_stages or {}).get(Stage.ANALYSIS_UNFINISHED)
    if analyzing:
        files_migrated += f" ({analyzing} analyzing)"
    return files_migrated


class EchoBuffer:
    """File-like object that returns each write, to stream a csv writer."""

    def write(self, value):
        """Return the written value instead of buffering it."""
        return value


class IntegrityTrackingSelect(forms.NullBooleanSelect):
    """NullBooleanSelect whose empty choice explains what None means."""

    def __init__(self, attrs=None):
        super().__init__(attrs)
        self.choices = (
            ("unknown", _("Follow the feature flag")),
            ("true", _("Yes")),
            ("false", _("No")),
        )


class ExtraTaskInfoAdminInline(admin.TabularInline):
    model = models.ExtraTaskInfo
    can_delete = False
    exclude = ["integrity_report"]
    readonly_fields = [
        "task_result",
        # Set by the code: a select would load every run.
        "migration_run",
        "get_task",
        "get_task_status",
        "get_task_date_created",
        "get_task_date_done",
        "has_integrity_check_passed",
        "request_id",
        "get_files_migrated",
        "get_integrity_stages",
    ]
    max_num = 0

    def get_queryset(self, request):
        return with_integrity_counts(super().get_queryset(request))

    def get_files_migrated(self, obj):
        return format_files_migrated(obj)

    get_files_migrated.short_description = "Files migrated"

    def get_integrity_stages(self, obj):
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:core_extrataskinfo_change", args=(obj.id,)),
            format_integrity_stages(obj.integrity_stages),
        )

    get_integrity_stages.short_description = "Integrity"

    def get_task(self, obj):
        return format_html(
            '<a href="{}">{}</a>',
            reverse(
                "admin:django_celery_results_taskresult_change",
                args=(obj.task_result.id,),
            ),
            obj.task_result.id,
        )

    get_task.short_description = "Task"

    def get_task_status(self, obj):
        return obj.task_result.status

    def get_task_date_created(self, obj):
        return obj.task_result.date_created

    def get_task_date_done(self, obj):
        return obj.task_result.date_done


class MigrationRunAdminInline(admin.TabularInline):
    model = models.MigrationRun
    fk_name = "workspace"
    can_delete = False
    fields = ["created_at", "status", "destination", "user", "is_truncated"]
    readonly_fields = fields
    max_num = 0

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user")


@admin.register(models.MigrationRun)
class MigrationRunAdmin(admin.ModelAdmin):
    list_display = ("id", "workspace", "destination", "status", "user", "created_at")
    list_filter = ("status", "destination")
    search_fields = ("id", "workspace__title", "workspace__source_id", "user__email")
    list_select_related = ("workspace", "user")
    raw_id_fields = ("workspace", "user", "source_token", "destination_token")


class CurrentRunStatusFilter(admin.SimpleListFilter):
    """Filter on the status the Status column shows: that of the most
    relevant run, as the workspace API sorts it."""

    title = "status"
    parameter_name = "run_status"

    def lookups(self, request, model_admin):
        return Workspace.Status.choices

    def queryset(self, request, queryset):
        if self.value() is None:
            return queryset
        # current_run_status is annotated by WorkspaceAdmin.get_queryset.
        return queryset.filter(current_run_status=self.value())


@admin.register(models.Workspace)
class WorkspaceAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "source_id",
        "source_type",
        "title",
        "organization",
        "get_status",
        "get_destination_statuses",
        "get_migration_user_email",
    )
    list_filter = (
        CurrentRunStatusFilter,
        "source_type",
        "is_file_integrity_tracked",
        "organization",
    )
    autocomplete_fields = ("organization",)
    search_fields = (
        "id",
        "source_id",
        "portal_id",
        "title",
        # The user of the run shown, not those of cleared or older runs.
        "current_run_user_email",
        "user__email",
    )
    inlines = [MigrationRunAdminInline, ExtraTaskInfoAdminInline]
    # Replaced by the runs, shown inline: nothing reads these columns any more,
    # editing them would change nothing. Removed with them.
    exclude = (
        "migration_user",
        "status",
        "destination_statuses",
        "destination_metadata",
        "is_truncated",
        "download_errors",
        "upload_errors",
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .prefetch_related(prefetch_migration_runs_by_relevance("user"))
            # To sort on the Status and User email columns, and filter on Status.
            .annotate(
                current_run_status=current_run_status(),
                current_run_user_email=Subquery(
                    outer_runs_by_relevance().values("user__email")[:1]
                ),
            )
        )

    @admin.display(description="Status", ordering="current_run_status")
    def get_status(self, obj):
        return obj.run_status

    @admin.display(description="Destination statuses")
    def get_destination_statuses(self, obj):
        return obj.run_destination_statuses

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "is_file_integrity_tracked":
            kwargs["widget"] = IntegrityTrackingSelect
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    actions = ["export_as_csv", "restore"]

    def restore(self, request, queryset):
        """Clear the finished runs of the workspaces, so that their users can
        migrate them anew from scratch. A workspace with a run in progress is
        left as is: its export is still running.

        Asks first: nothing in the admin undoes it.
        """
        if request.POST.get("post") != "yes":
            return TemplateResponse(
                request,
                "admin/workspace_restore_confirmation.html",
                {
                    **self.admin_site.each_context(request),
                    "title": "Restore to migrate anew from scratch",
                    "queryset": queryset,
                    "action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
                },
            )
        busy = set(
            MigrationRun.objects.in_progress()
            .filter(workspace__in=queryset)
            .values_list("workspace_id", flat=True)
        )
        restored = list(queryset.exclude(id__in=busy).values_list("id", flat=True))
        # Cleared runs are hidden from their workspace and kept as history.
        cleared = MigrationRun.objects.filter(
            workspace__in=restored,
            status__in=[MigrationRun.Status.SUCCESS, MigrationRun.Status.FAILURE],
        ).update(status=MigrationRun.Status.CLEARED, updated_at=timezone.now())
        logger.info(
            "workspaces_restored",
            admin_user_id=str(request.user.id),
            workspace_ids=[str(pk) for pk in restored],
            runs_cleared=cleared,
            skipped_in_progress=[str(pk) for pk in busy],
        )
        self.message_user(
            request,
            f"{len(restored)} workspace(s) restored ({cleared} run(s) cleared).",
        )
        if busy:
            self.message_user(
                request,
                f"{len(busy)} workspace(s) left as is: a migration is in progress.",
                messages.WARNING,
            )
        return None

    restore.short_description = "Restore to migrate anew from scratch"

    @admin.display(description="User email", ordering="current_run_user_email")
    def get_migration_user_email(self, obj):
        run = obj.current_migration_run()
        return run.user.email if run and run.user else ""

    def export_as_csv(self, request, queryset):
        meta = self.model._meta  # noqa: SLF001

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f"attachment; filename={meta}.csv"
        writer = csv.writer(response)

        backend = ResanaBackend()
        # One query per domain, not per workspace.
        organizations = {}

        def organization_name(email):
            domain = email.split("@")[-1]
            if domain not in organizations:
                organizations[domain] = backend.get_mapping_from_email(
                    email
                ).resana_organization_name
            return organizations[domain]

        # The runs are prefetched by get_queryset.
        queryset = queryset.annotate(
            last_task_date=Subquery(
                ExtraTaskInfo.objects.filter(workspace=OuterRef("pk"))
                # A cleared run is hidden, as in the status columns.
                .exclude(migration_run__status=MigrationRun.Status.CLEARED)
                .order_by("-id")
                .values("task_result__date_done")[:1]
            )
        )

        writer.writerow(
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
            ]
        )
        for workspace in queryset:
            writer.writerow(self._export_csv_row(organization_name, workspace))

        return response

    @staticmethod
    def _export_csv_row(organization_name, workspace):
        """domain email, titre du workspace, organisation destination, date,
        archive (o/n), resana (o/n), drive (o/n), id du dossier racine Drive"""
        run = workspace.current_migration_run()
        user = run.user if run else None
        latest_runs = workspace.latest_migration_runs()
        return [
            user.email if user else "",
            user.email.split("@")[1] if user else "",
            workspace.title,
            organization_name(user.email) if user else "",
            workspace.last_task_date or "",
            *(
                latest_runs[name].workspace_status
                if name in latest_runs
                else Workspace.Status.NONE
                for name in ("archive", "resana", "drive")
            ),
            (
                latest_runs["drive"].destination_metadata.get("workspace_id", "")
                if "drive" in latest_runs
                else ""
            ),
        ]

    export_as_csv.short_description = "Export Selected"


@admin.register(models.Organization)
class OrganizationAdmin(admin.ModelAdmin):
    """Organizations and their administrators."""

    list_display = ("name", "source_id", "last_sync")
    search_fields = ("name", "source_id")
    filter_horizontal = ("admins",)


@admin.register(models.FeatureFlag)
class FeatureFlagAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active")
    autocomplete_fields = ("users",)


@admin.register(models.ResanaEmailMapping)
class ResanaEmailMappingAdmin(admin.ModelAdmin):
    search_fields = (
        "id",
        "domain",
        "resana_organization_name",
        "resana_organization_uuid",
    )


@admin.register(models.ExtraTaskInfo)
class ExtraTaskInfoAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "get_workspace",
        "get_user",
        "get_task",
        "get_task_status",
        "get_task_date_created",
        "get_task_date_done",
        "has_integrity_check_passed",
        "get_files_migrated",
    ]
    list_filter = ["has_integrity_check_passed"]
    exclude = ["integrity_report"]
    readonly_fields = [
        "has_integrity_check_passed",
        "request_id",
        # Set by the code: a select would load every run.
        "migration_run",
        "get_integrity_summary",
        "get_integrity_files",
    ]
    actions = ["export_integrity_csv"]

    def get_queryset(self, request):
        # The per-file listing can weigh megabytes: loaded only when displayed.
        return with_integrity_counts(super().get_queryset(request))

    def get_files_migrated(self, obj):
        return format_files_migrated(obj)

    get_files_migrated.short_description = "Files migrated"

    def get_integrity_summary(self, obj):
        summary = obj.integrity_report.get("summary")
        if not summary:
            return "No integrity report for this run."
        return format_html_join(
            "",
            "<div>{}: {}</div>",
            (
                (key, format_integrity_stages(value) if key == "stages" else value)
                for key, value in summary.items()
            ),
        )

    get_integrity_summary.short_description = "Integrity summary"

    def get_integrity_files(self, obj):
        rows = obj.integrity_report.get("files")
        if not rows:
            return "No integrity report for this run."
        shown_rows = rows_by_severity(rows)[:INTEGRITY_FILES_DISPLAY_LIMIT]
        csv_link = format_html(
            '<p><a href="{}">Download the full listing as CSV</a></p>',
            reverse("admin:core_extrataskinfo_integrity_csv", args=(obj.id,)),
        )
        if len(shown_rows) < len(rows):
            csv_link = format_html(
                "<p>Showing {} of {} rows, most severe first.</p>{}",
                len(shown_rows),
                len(rows),
                csv_link,
            )
        header = format_html_join(
            "", "<th>{}</th>", ((column,) for column in REPORT_COLUMNS)
        )
        body = format_html_join(
            "",
            "<tr>{}</tr>",
            (
                (
                    format_html_join(
                        "",
                        "<td>{}</td>",
                        ((row.get(column, ""),) for column in REPORT_COLUMNS),
                    ),
                )
                for row in shown_rows
            ),
        )
        return format_html(
            "{}<table><thead><tr>{}</tr></thead><tbody>{}</tbody></table>",
            csv_link,
            header,
            body,
        )

    get_integrity_files.short_description = "Integrity files"

    def export_integrity_csv(self, request, queryset):
        writer = csv.DictWriter(
            EchoBuffer(),
            fieldnames=["task_id", "workspace_id", *REPORT_COLUMNS],
            extrasaction="ignore",
        )

        def lines():
            yield writer.writeheader()
            # get_queryset() defers the report: load it with the runs, not per
            # run, and one run at a time so a large selection never sits in memory.
            runs = queryset.defer(None).select_related("task_result")
            for extra_task in runs.iterator(chunk_size=1):
                for row in extra_task.integrity_report.get("files", []):
                    yield writer.writerow(
                        {
                            "task_id": extra_task.task_result.task_id,
                            "workspace_id": extra_task.workspace_id,
                            **row,
                        }
                    )

        response = StreamingHttpResponse(lines(), content_type="text/csv")
        response["Content-Disposition"] = "attachment; filename=integrity_report.csv"
        return response

    export_integrity_csv.short_description = "Export integrity report as CSV"

    def get_urls(self):
        return [
            path(
                "<path:object_id>/integrity-csv/",
                self.admin_site.admin_view(self.integrity_csv_view),
                name="core_extrataskinfo_integrity_csv",
            ),
            *super().get_urls(),
        ]

    def integrity_csv_view(self, request, object_id):
        """CSV export of a single run, linked from its detail page."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        # get_object() returns None for an unknown or malformed id.
        extra_task = self.get_object(request, object_id)
        if extra_task is None:
            raise Http404
        return self.export_integrity_csv(
            request, ExtraTaskInfo.objects.filter(pk=extra_task.pk)
        )

    def get_workspace(self, obj):
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:core_workspace_change", args=(obj.workspace.id,)),
            obj.workspace.title,
        )

    get_workspace.short_description = "Workspace"

    def get_user(self, obj):
        if not obj.user:
            return "-"
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:core_user_change", args=(obj.user.id,)),
            obj.user.email,
        )

    get_user.short_description = "User"

    def get_task(self, obj):
        return format_html(
            '<a href="{}">{}</a>',
            reverse(
                "admin:django_celery_results_taskresult_change",
                args=(obj.task_result.id,),
            ),
            obj.task_result.id,
        )

    get_task.short_description = "Task"

    def get_task_status(self, obj):
        return obj.task_result.status

    def get_task_date_created(self, obj):
        return obj.task_result.date_created

    def get_task_date_done(self, obj):
        return obj.task_result.date_done


# Importing django_celery_results.admin registers its own TaskResultAdmin:
# replace it to show the migration context (workspace, user).
admin.site.unregister(TaskResult)


@admin.register(TaskResult)
class TaskResultListAdmin(TaskResultAdmin):
    """Replace the django_celery_results TaskResult admin to show the
    related workspace and user."""

    list_display = (
        *(
            field_name
            for field_name in TaskResultAdmin.list_display
            if field_name not in ("periodic_task_name", "task_name")
        ),
        "get_workspace",
        "get_user",
        "get_error",
    )
    list_filter = TaskResultAdmin.list_filter
    search_fields = (
        *TaskResultAdmin.search_fields,
        "extrataskinfo__workspace__title",
        "extrataskinfo__user__email",
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                "extrataskinfo",
                "extrataskinfo__workspace",
                "extrataskinfo__user",
            )
        )

    def get_workspace(self, obj):
        extra_task = getattr(obj, "extrataskinfo", None)
        if extra_task is None:
            return "-"
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:core_workspace_change", args=(extra_task.workspace.id,)),
            extra_task.workspace.title,
        )

    get_workspace.short_description = "Workspace"
    get_workspace.admin_order_field = "extrataskinfo__workspace__title"

    def get_user(self, obj):
        extra_task = getattr(obj, "extrataskinfo", None)
        if extra_task is None or extra_task.user is None:
            return "-"
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:core_user_change", args=(extra_task.user.id,)),
            extra_task.user.email,
        )

    get_user.short_description = "User"
    get_user.admin_order_field = "extrataskinfo__user__email"

    def get_error(self, obj):
        """Class name of the exception raised at the end of a traceback.

        Chained exceptions print one traceback each, the raised one comes last.
        """
        # The frames of a traceback are indented: the first unindented line after them
        # starts with the dotted path of the exception, whatever its message contains.
        traceback_error_regex = re.compile(
            r"^Traceback \(most recent call last\):\n(?:[ \t].*\n)+([^\s:]+)",
            re.MULTILINE,
        )

        errors = traceback_error_regex.findall(obj.traceback or "")
        if not errors:
            return "-"
        return errors[-1].rsplit(".", 1)[-1]

    get_error.short_description = "Error"
