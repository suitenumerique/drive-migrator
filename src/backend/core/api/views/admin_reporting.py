"""Organization admin reporting: context and workspace list."""

from django.conf import settings

import structlog
from celery import states
from django_celery_results.models import TaskResult
from requests.exceptions import RequestException
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.status import HTTP_202_ACCEPTED
from rest_framework.views import APIView

from core.admin_reporting import (
    admin_workspaces,
    eligible_count,
    ensure_workspace_admin,
    organization_stats,
    require_organization,
    validate_list_params,
)
from core.api import APIException
from core.api.admin_serializers import (
    AdminContextSerializer,
    AdminManagersSerializer,
    AdminOrganizationSerializer,
    AdminStatsSerializer,
    AdminWorkspaceSerializer,
)
from core.api.permissions import AdminReportingEnabled
from core.api.source_token import ensure_resana_source_token
from core.backends.organization_sync import (
    claim_organization_sync,
    release_organization_sync,
    sync_task_organization,
)
from core.backends.source import SourceManager
from core.models import Workspace
from core.processing.tasks import sync_organization_workspaces
from core.retrying_session import limited_retries
from core.sources.resana.resana_members_client import ResanaPortalError
from core.sources.resana.token_manager import ResanaTokenExpired

# The portal can refuse with HTTP 200 and an error object: that is a source
# failure for the admin too, not a server error.
_SOURCE_ERRORS = (RequestException, ResanaPortalError)

logger = structlog.get_logger(__name__)


class AdminWorkspacePagination(PageNumberPagination):
    """Page sizes from the admin contract, not the global page of 1000."""

    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 100

    def __init__(self, eligible=0):
        super().__init__()
        self.eligible_count = eligible

    def get_paginated_response(self, data):
        """Add eligible_count next to the usual page links."""
        return Response(
            {
                "count": self.page.paginator.count,
                "eligible_count": self.eligible_count,
                "next": self.get_next_link(),
                "previous": self.get_previous_link(),
                "results": data,
            }
        )


class AdminContextAPIView(APIView):
    """Organizations the signed-in user administers."""

    permission_classes = [AdminReportingEnabled]

    def get(self, request):
        """Return the organizations the signed-in user administers."""
        return Response(AdminContextSerializer(request.user).data)


class AdminWorkspacesAPIView(APIView):
    """Workspaces of one organization the user administers."""

    permission_classes = [AdminReportingEnabled]

    def get(self, request):
        """Return one page of workspaces for the requested organization."""
        params = validate_list_params(request.query_params)
        organization = require_organization(
            request.user, request.query_params.get("organization")
        )
        queryset = admin_workspaces(organization, params)
        paginator = AdminWorkspacePagination(eligible_count(queryset, params["status"]))
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(
            AdminWorkspaceSerializer(page, many=True).data
        )


class AdminStatsAPIView(APIView):
    """Organization-wide counts behind the indicator tiles."""

    permission_classes = [AdminReportingEnabled]

    def get(self, request):
        """Return organization-wide counts for the indicator tiles."""
        organization = require_organization(
            request.user, request.query_params.get("organization")
        )
        return Response(AdminStatsSerializer(organization_stats(organization)).data)


class AdminWorkspaceManagersAPIView(APIView):
    """Managers of one workspace, loaded when the admin opens the modal."""

    permission_classes = [AdminReportingEnabled]

    def get(self, request, workspace_id):
        """Return the managers of one workspace the user administers."""
        try:
            workspace = Workspace.objects.select_related("organization").get(
                pk=workspace_id
            )
        except Workspace.DoesNotExist as exc:
            raise APIException("NotOrganizationAdmin") from exc
        ensure_workspace_admin(request.user, workspace)
        return Response(AdminManagersSerializer(workspace).data)


class AdminOrganizationsSynchronizeAPIView(APIView):
    """Refresh the organizations the signed-in user administers, in this request.

    This route is the only trigger of the membership refresh: neither the
    Resana login nor the animator synchronize endpoint calls it. A source
    error answers SourceUnavailable and keeps the stored links, so the last
    known organizations stay readable.
    """

    permission_classes = [AdminReportingEnabled]

    def post(self, request):
        """Refresh administered organizations and return the stored list."""
        try:
            # Runs inside the web request: retrying a hanging source would
            # outlast the server's timeout, so each API call is tried once.
            with limited_retries(max_attempts=1):
                SourceManager().sync_administered_organizations(request.user)
        except ResanaTokenExpired as exc:
            raise APIException("ResanaTokenRequired") from exc
        except _SOURCE_ERRORS as exc:
            raise APIException("SourceUnavailable") from exc
        organizations = request.user.administered_organizations.order_by(
            "name", "source_id"
        )
        return Response(AdminOrganizationSerializer(organizations, many=True).data)


class AdminOrganizationSynchronizeAPIView(APIView):
    """Queue a refresh of one organization's workspaces. Nothing runs inline.

    The refresh makes two portal calls per space, one after the other: on a
    large organization it outlasts Gunicorn's request timeout, so a Celery
    task does it. Answers 202 with the task id. A second post while a refresh
    is queued or running answers the same task id and queues nothing. The
    admin UI then polls AdminOrganizationSynchronizeStatusAPIView with that
    task id to see a failure, and reads last_sync from the admin context to
    see it finish.
    """

    permission_classes = [AdminReportingEnabled]

    def post(self, request, source_id):
        """Queue a workspace sync for one administered organization."""
        organization = require_organization(request.user, source_id)
        # Refused now rather than minutes later as a generic task failure.
        if SourceManager().get_backend().source_type == "resana":
            ensure_resana_source_token(request.user)
        task_id, created = claim_organization_sync(organization.source_id)
        logger.info(
            "admin_organization_sync_requested",
            organization_id=organization.source_id,
            user_id=str(request.user.id),
            task_id=task_id,
            queued=created,
        )
        if created:
            try:
                sync_organization_workspaces.apply_async(
                    args=[str(request.user.id), organization.source_id],
                    task_id=task_id,
                )
            except Exception:
                # Nothing was queued: free the lock so the admin can retry.
                release_organization_sync(organization.source_id)
                raise
        # The lock lifetime, so the admin UI stops waiting when the lock ends
        # instead of relying on a value baked into the frontend build.
        return Response(
            {
                "task_id": task_id,
                "timeout_seconds": settings.ADMIN_ORG_SYNC_TIMEOUT_SECONDS,
            },
            status=HTTP_202_ACCEPTED,
        )


class AdminOrganizationSynchronizeStatusAPIView(APIView):
    """State of one refresh queued by AdminOrganizationSynchronizeAPIView.

    Answers pending, success or failure, so the admin UI stops waiting as soon
    as the task fails instead of waiting for last_sync until its timeout.
    A task id that is unknown, expired, or of another organization answers
    NotOrganizationAdmin, like an organization the user does not administer.
    """

    permission_classes = [AdminReportingEnabled]

    def get(self, request, source_id, task_id):
        """Return the state of one queued organization refresh."""
        organization = require_organization(request.user, source_id)
        if sync_task_organization(task_id) != organization.source_id:
            raise APIException("NotOrganizationAdmin")
        status = (
            TaskResult.objects.filter(task_id=task_id)
            .values_list("status", flat=True)
            .first()
        )
        if status == states.SUCCESS:
            state = "success"
        elif status in states.PROPAGATE_STATES:
            state = "failure"
        else:
            state = "pending"
        return Response({"state": state})
