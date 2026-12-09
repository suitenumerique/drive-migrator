"""Read models for the organization admin reporting API.

Organizations and their workspaces are stored locally. These helpers only
read that data: they do not call Resana.
"""

from django.db import connection
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    DateTimeField,
    Exists,
    F,
    Func,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.expressions import RawSQL
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast
from django.db.models.lookups import Exact

from core.api import APIException
from core.api.views.workspaces import with_latest_integrity
from core.models import (
    ExtraTaskInfo,
    FeatureFlag,
    MigrationRun,
    Organization,
    User,
    Workspace,
)

ORDERING_FIELDS = {
    "title",
    "status",
    "connected_count",
    "source_files_count",
    "migrated_at",
}
STATUS_FILTERS = {
    "not_migrated",
    "NONE",
    "PENDING",
    "migrated",
    "GAP",
    "FAILURE",
    "LOCKED",
}
PAGE_SIZES = {"25", "50", "100"}
RUNNING_TASK_STATUS = "STARTED"

# File counts and managers_count use ORM expressions.
# Member search and connected_count still use jsonb_array_elements RawSQL:
# Django cannot unnest a JSON array into rows. That RawSQL goes away once
# members live on a WorkspaceMember model (workspace FK, first name, name,
# email).


def _q(name: str) -> str:
    """Quote a SQL identifier for the current database."""
    return connection.ops.quote_name(name)


def _json_members_expr() -> str:
    """Treat a non-array members value as [] so jsonb_array_* does not error."""
    members = f"{_q(Workspace._meta.db_table)}.members"  # noqa: SLF001
    return (
        "CASE WHEN jsonb_typeof("
        + members
        + ") = 'array' THEN "
        + members
        + " ELSE '[]'::jsonb END"
    )


def _members_match_sql() -> str:
    """Unaccent search on concatenated firstName, name and email of each member.

    Remove once members are stored on WorkspaceMember.
    """
    return (
        "EXISTS (SELECT 1 FROM jsonb_array_elements("  # noqa: S608
        + _json_members_expr()
        + ") AS member WHERE strpos(lower(unaccent(concat_ws(' ', "
        + "member->>'firstName', member->>'name', member->>'email'))), "
        + "lower(unaccent(%s))) > 0)"
    )


def _connected_count_sql() -> RawSQL:
    """Count distinct member emails that match a User linked to this workspace.

    Needs jsonb_array_elements joined to User.email; Django cannot unnest JSON.
    Remove once members are stored on WorkspaceMember.
    """
    link = User.workspaces.through
    members = _json_members_expr()
    sql = (
        "(SELECT COUNT(DISTINCT lower(member->>'email')) FROM jsonb_array_elements("  # noqa: S608
        + members
        + ") AS member WHERE COALESCE(member->>'email', '') <> '' AND EXISTS ("
        + "SELECT 1 FROM "
        + _q(User._meta.db_table)  # noqa: SLF001
        + " AS account INNER JOIN "
        + _q(link._meta.db_table)  # noqa: SLF001
        + " AS link ON link."
        + _q(link._meta.get_field("user").column)  # noqa: SLF001
        + " = account."
        + _q(User._meta.pk.column)  # noqa: SLF001
        + " WHERE link."
        + _q(link._meta.get_field("workspace").column)  # noqa: SLF001
        + " = "
        + _q(Workspace._meta.db_table)  # noqa: SLF001
        + "."
        + _q(Workspace._meta.pk.column)  # noqa: SLF001
        + " AND lower(account."
        + _q(User._meta.get_field("email").column)  # noqa: SLF001
        + ") = lower(member->>'email')))"
    )
    return RawSQL(sql, [], output_field=IntegerField())


def _managers_count():
    """Length of members when it is a JSON array, else 0."""
    is_array = Exact(
        Func(F("members"), function="jsonb_typeof", output_field=TextField()),
        Value("array"),
    )
    return Case(
        When(
            is_array,
            then=Func(
                F("members"),
                function="jsonb_array_length",
                output_field=IntegerField(),
            ),
        ),
        default=Value(0),
        output_field=IntegerField(),
    )


def _source_files_count():
    """Integer file count of the latest run, so the column can be ordered.

    with_latest_integrity already reads this path as jsonb, which ORDER BY
    cannot use as an integer. KeyTextTransform unwraps a JSON string such as
    "12" before Cast, which CAST(jsonb AS integer) would not.
    """
    count = Cast(
        KeyTextTransform(
            "source_files_count",
            KeyTransform("summary", "integrity_report"),
        ),
        IntegerField(),
    )
    return Subquery(
        ExtraTaskInfo.objects.filter(workspace=OuterRef("pk"))
        .order_by("-id")
        .annotate(source_files_as_int=count)
        .values("source_files_as_int")[:1],
        output_field=IntegerField(),
    )


def _choice(params, name: str, allowed: set[str]) -> str | None:
    """Return a query value if it is one of `allowed`, else InvalidQueryParam."""
    value = params.get(name)
    if value in (None, ""):
        return None
    if value not in allowed:
        raise APIException("InvalidQueryParam")
    return value


def _runs_by_relevance(destination: str | None = None):
    """The runs of the outer workspace, the one current_migration_run returns first."""
    runs = MigrationRun.objects.filter(workspace=OuterRef("pk"))
    if destination:
        runs = runs.filter(destination=destination)
    return runs.by_relevance()


def _as_workspace_status(raw: str) -> Case:
    """The run status annotated as raw, named as Workspace.Status (see
    MigrationRun.workspace_status). NONE without a run."""
    return Case(
        When(
            **{f"{raw}__in": MigrationRun.IN_PROGRESS_STATUSES},
            then=Value(Workspace.Status.PENDING),
        ),
        When(**{f"{raw}__isnull": True}, then=Value(Workspace.Status.NONE)),
        default=F(raw),
        output_field=CharField(),
    )


def _annotate_run_statuses(queryset):
    """Add the statuses the reporting reads, from the runs of each workspace.

    admin_status is that of the run the workspace API displays, drive_status
    and archive_status that of the latest run of each destination, and
    run_upload_errors the files the displayed run's destination refused.
    """
    queryset = queryset.annotate(
        **{
            f"{name}_run_status": Subquery(
                _runs_by_relevance(destination).values("status")[:1]
            )
            for name, destination in (
                ("admin", None),
                ("drive", "drive"),
                ("archive", "archive"),
            )
        },
        run_upload_errors=Subquery(
            _runs_by_relevance().values("upload_errors")[:1],
            output_field=JSONField(),
        ),
    )
    return queryset.annotate(
        admin_status=_as_workspace_status("admin_run_status"),
        drive_status=_as_workspace_status("drive_run_status"),
        archive_status=_as_workspace_status("archive_run_status"),
    )


# A migration already pending, failed, or finished wins over a source lock.
_MIGRATION_STATUSES = (
    Workspace.Status.PENDING,
    Workspace.Status.FAILURE,
    Workspace.Status.SUCCESS,
)


def _displayed_locked_q() -> Q:
    """Rows display_status reports as LOCKED: frozen and not yet in a migration."""
    return Q(is_source_locked=True) & ~Q(admin_status__in=_MIGRATION_STATUSES)


def _not_migrated_q() -> Q:
    """NONE or FAILURE, except rows shown as LOCKED."""
    return (
        Q(admin_status__in=[Workspace.Status.NONE, Workspace.Status.FAILURE])
        & ~_displayed_locked_q()
    )


def _gap_q() -> Q:
    """SUCCESS rows the list displays as GAP (refused files or failed integrity)."""
    return Q(admin_status=Workspace.Status.SUCCESS) & (
        Q(has_integrity_check_passed=False) | ~Q(run_upload_errors=[])
    )


def _is_gap(workspace: Workspace) -> bool:
    """Python counterpart of `_gap_q` for a serialized row."""
    if workspace.admin_status != Workspace.Status.SUCCESS:
        return False
    if workspace.run_upload_errors:
        return True
    return workspace.has_integrity_check_passed is False


def _apply_search(queryset, term: str):
    """Match the title (unaccent) or a manager name/email inside members JSON."""
    match = RawSQL(
        _members_match_sql(),
        [term],
        output_field=BooleanField(),
    )
    return queryset.annotate(member_match=match).filter(
        Q(title__unaccent__icontains=term) | Q(member_match=True)
    )


def _apply_filters(queryset, params: dict):
    """Restrict the annotated queryset to the validated list query.

    origin=admin matches nothing: no route records an administrator launch yet.
    """
    match params["status"]:
        case "LOCKED":
            queryset = queryset.filter(_displayed_locked_q())
        case "NONE":
            # A NONE row frozen on the source is displayed as LOCKED.
            queryset = queryset.filter(
                Q(admin_status=Workspace.Status.NONE) & ~_displayed_locked_q()
            )
        case "not_migrated":
            queryset = queryset.filter(_not_migrated_q())
        case "migrated":
            queryset = queryset.filter(admin_status=Workspace.Status.SUCCESS)
        case "GAP":
            queryset = queryset.filter(_gap_q())
        case None:
            pass
        case status:
            queryset = queryset.filter(admin_status=status)

    if params["target"]:
        queryset = queryset.exclude(admin_status=Workspace.Status.NONE).filter(
            admin_target=params["target"]
        )
    match params["connected"]:
        case "yes":
            queryset = queryset.filter(connected_count__gt=0)
        case "no":
            queryset = queryset.filter(connected_count=0)
        case _:
            pass
    match params["origin"]:
        case "manager":
            queryset = queryset.filter(has_run=True)
        case "admin":
            queryset = queryset.none()
        case _:
            pass
    if params["search"]:
        queryset = _apply_search(queryset, params["search"])
    return queryset


def admin_reporting_is_enabled() -> bool:
    """True only when the flag row exists and is active.

    Unlike core.utils.is_feature(), a missing row stays disabled.
    """
    return FeatureFlag.objects.filter(
        name=FeatureFlag.Name.ADMIN_REPORTING, is_active=True
    ).exists()


def require_organization(user, source_id: str | None) -> Organization:
    """Return the organization `user` administers, or refuse the request.

    An unknown id and an organization the user does not administer both
    answer NotOrganizationAdmin. The M2M lookup lives on User; this
    helper only maps the result onto API errors.
    """
    if not source_id:
        raise APIException("InvalidQueryParam")
    organization = user.get_administered_organization(source_id)
    if organization is None:
        raise APIException("NotOrganizationAdmin")
    return organization


def ensure_workspace_admin(user, workspace: Workspace) -> Organization:
    """Refuse when the workspace has no organization or the user is not its admin."""
    if not user.administers(workspace.organization):
        raise APIException("NotOrganizationAdmin")
    return workspace.organization


def validate_list_params(params) -> dict:
    """Validate the list query string. Raises InvalidQueryParam."""
    page_size = params.get("page_size")
    if page_size in (None, ""):
        page_size = "50"
    elif page_size not in PAGE_SIZES:
        raise APIException("InvalidQueryParam")

    ordering = params.get("ordering")
    if ordering in (None, ""):
        ordering = "title"
    field = ordering[1:] if ordering.startswith("-") else ordering
    if field not in ORDERING_FIELDS:
        raise APIException("InvalidQueryParam")

    return {
        "page_size": int(page_size),
        "ordering": ordering,
        "search": (params.get("search") or "").strip(),
        "status": _choice(params, "status", STATUS_FILTERS),
        "target": _choice(params, "target", {"drive", "archive"}),
        "connected": _choice(params, "connected", {"yes", "no"}),
        "origin": _choice(params, "origin", {"manager", "admin"}),
    }


def annotate_admin_workspaces(queryset):
    """Add the derived columns the list filters, sorts and serializes."""
    queryset = _annotate_run_statuses(with_latest_integrity(queryset)).annotate(
        has_run=Exists(ExtraTaskInfo.objects.filter(workspace=OuterRef("pk"))),
        latest_task_status=Subquery(
            ExtraTaskInfo.objects.filter(workspace=OuterRef("pk"))
            .order_by("-id")
            .values("task_result__status")[:1]
        ),
        migrated_at=Subquery(
            ExtraTaskInfo.objects.filter(
                workspace=OuterRef("pk"),
                task_result__status="SUCCESS",
            )
            .order_by("-id")
            .values("task_result__date_done")[:1],
            output_field=DateTimeField(),
        ),
        connected_count=_connected_count_sql(),
        managers_count=_managers_count(),
    )
    return queryset.annotate(
        admin_target=Case(
            When(
                ~Q(drive_status=Workspace.Status.NONE)
                & Q(archive_status=Workspace.Status.NONE),
                then=Value("drive"),
            ),
            When(
                Q(drive_status=Workspace.Status.NONE)
                & ~Q(archive_status=Workspace.Status.NONE),
                then=Value("archive"),
            ),
            When(
                ~Q(drive_status=Workspace.Status.NONE)
                & ~Q(archive_status=Workspace.Status.NONE)
                & Q(drive_status=F("admin_status")),
                then=Value("drive"),
            ),
            When(
                ~Q(drive_status=Workspace.Status.NONE)
                & ~Q(archive_status=Workspace.Status.NONE)
                & Q(archive_status=F("admin_status")),
                then=Value("archive"),
            ),
            When(
                ~Q(drive_status=Workspace.Status.NONE)
                & ~Q(archive_status=Workspace.Status.NONE),
                then=Value("drive"),
            ),
            default=Value(None),
            output_field=CharField(null=True),
        ),
        source_files_count=_source_files_count(),
    )


def admin_workspaces(organization: Organization, params: dict):
    """Return the filtered, annotated, ordered workspaces of one organization."""
    queryset = annotate_admin_workspaces(
        Workspace.objects.filter(organization=organization)
    )
    queryset = _apply_filters(queryset, params)
    # status sorts on the status of the displayed run, not the Workspace column.
    ordering = params["ordering"].replace("status", "admin_status")
    return queryset.order_by(ordering, "id")


def organization_stats(organization: Organization) -> dict:
    """Counts for the whole organization, not the current page.

    One aggregate. Status counts read the runs. Drive and archive
    each count a successful destination, so a workspace migrated to both is
    counted twice. Only the connected tile needs the member-link subquery.
    not_migrated excludes rows shown as LOCKED. Locked counts those rows:
    frozen on the source and not already pending, failed, or finished.
    """
    totals = (
        _annotate_run_statuses(Workspace.objects.filter(organization=organization))
        .annotate(connected_count=_connected_count_sql())
        .aggregate(
            resana=Count("pk"),
            connected=Count("pk", filter=Q(connected_count__gt=0)),
            not_migrated=Count("pk", filter=_not_migrated_q()),
            pending=Count("pk", filter=Q(admin_status=Workspace.Status.PENDING)),
            failure=Count("pk", filter=Q(admin_status=Workspace.Status.FAILURE)),
            drive=Count("pk", filter=Q(drive_status=Workspace.Status.SUCCESS)),
            archive=Count("pk", filter=Q(archive_status=Workspace.Status.SUCCESS)),
            locked=Count("pk", filter=_displayed_locked_q()),
        )
    )
    return {
        "last_sync": organization.last_sync,
        "resana": totals["resana"],
        "connected": totals["connected"],
        "not_migrated": totals["not_migrated"],
        "locked": totals["locked"],
        "drive": totals["drive"],
        "archive": totals["archive"],
        "pending": totals["pending"],
        "failure": totals["failure"],
    }


def eligible_count(queryset, status_filter: str | None) -> int:
    """How many rows of `queryset` an administrator could launch.

    NONE and FAILURE, plus LOCKED only when the list is filtered on LOCKED.
    R1 has no admin-launch route; the count stays for the R2 contract.
    """
    if status_filter == "LOCKED":
        return queryset.filter(_displayed_locked_q()).count()
    return queryset.filter(_not_migrated_q()).count()


def display_status(workspace: Workspace) -> str:
    """SUCCESS with refused files or a failed integrity check is shown as GAP.

    A source lock is LOCKED unless a migration is already pending, failed,
    or finished.
    """
    if _is_gap(workspace):
        return "GAP"
    if workspace.admin_status in _MIGRATION_STATUSES:
        return workspace.admin_status
    if workspace.is_source_locked:
        return "LOCKED"
    return workspace.admin_status


def workspace_queue(workspace: Workspace) -> str | None:
    """queued or running when the workspace is PENDING, else None."""
    if workspace.admin_status != Workspace.Status.PENDING:
        return None
    if workspace.latest_task_status == RUNNING_TASK_STATUS:
        return "running"
    return "queued"


def manager_rows(workspace: Workspace) -> list[dict]:
    """Animateurs of one space, connected ones first.

    Each row has name, email, connected and last_login. last_login is set
    only when the animator has an account linked to this workspace.
    """
    raw_members = workspace.members if isinstance(workspace.members, list) else []
    linked = {
        account.email.lower(): account.last_login
        for account in User.objects.filter(
            workspaces=workspace, email__isnull=False
        ).exclude(email="")
    }
    rows = []
    for entry in raw_members:
        if not isinstance(entry, dict):
            continue
        email = (entry.get("email") or "").strip()
        first = (entry.get("firstName") or "").strip()
        last = (entry.get("name") or "").strip()
        label = " ".join(part for part in (first, last) if part).strip()
        if not label:
            label = email or "—"
        is_linked = bool(email and email.lower() in linked)
        rows.append(
            {
                "name": label,
                "email": email,
                "connected": is_linked,
                "last_login": linked.get(email.lower()) if is_linked else None,
            }
        )
    rows.sort(
        key=lambda row: (
            not row["connected"],
            row["name"].casefold(),
            row["email"].casefold(),
        )
    )
    return rows
