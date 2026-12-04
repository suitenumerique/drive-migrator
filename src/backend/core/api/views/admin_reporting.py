"""Organization admin reporting: context and workspace list."""

from requests.exceptions import RequestException
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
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
from core.backends.source import SourceManager
from core.models import Workspace
from core.retrying_session import limited_retries
from core.sources.resana.resana_members_client import ResanaPortalError
from core.sources.resana.token_manager import ResanaTokenExpired

# The portal can refuse with HTTP 200 and an error object: that is a source
# failure for the admin too, not a server error.
_SOURCE_ERRORS = (RequestException, ResanaPortalError)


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
    """Refresh one organization's workspaces from the source, in this request.

    Answers 200 with last_sync once the rows are stored; a source error
    stores nothing and leaves last_sync unchanged. Two admins refreshing the same organization are serialized by a row
    lock in sync_organization_workspaces(), not by a cache lock.
    """

    permission_classes = [AdminReportingEnabled]

    def post(self, request, source_id):
        """Refresh the workspaces of one administered organization."""
        organization = require_organization(request.user, source_id)
        try:
            # Runs inside the web request: retrying a hanging source would
            # outlast the server's timeout, so each API call is tried once.
            # Member lists are fetched one after the other: if a large
            # organization makes this refresh time out, move it to a Celery
            # task instead of parallelizing the portal calls.
            with limited_retries(max_attempts=1):
                SourceManager().sync_organization_workspaces(
                    request.user, organization.source_id
                )
        except ResanaTokenExpired as exc:
            raise APIException("ResanaTokenRequired") from exc
        except _SOURCE_ERRORS as exc:
            raise APIException("SourceUnavailable") from exc
        organization.refresh_from_db()
        last_sync = organization.last_sync
        return Response({"last_sync": last_sync.isoformat() if last_sync else None})
