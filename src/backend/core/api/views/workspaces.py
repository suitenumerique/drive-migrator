"""Workspaces viewsets"""
from django.db.models import JSONField, OuterRef, Subquery
from django.db.models.functions import Lower
from django.forms.fields import UUIDField

from django_filters.rest_framework import DjangoFilterBackend, FilterSet
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from ...backends.destination import DestinationRegistry
from ...destinations.resana.resana_backend import ResanaBackend
from ...models import (
    ExtraTaskInfo,
    MigrationRun,
    Workspace,
    current_run_status,
    prefetch_migration_runs_by_relevance,
)
from ...processing.folder_helper import ARCHIVE_S3_KEY, ArchiveManager
from ...processing.rejected_files import RejectedFilesArchive
from ...sources.osmose.serializers import WorkspaceSerializer
from ..filters import MultipleValueFilter
from ..permissions import IsAuthenticated


class WorkspacesFilterSet(FilterSet):
    """FilterSet for Workspaces."""

    id = MultipleValueFilter(field_class=UUIDField)

    class Meta:
        model = Workspace
        fields = ["id"]


def with_latest_integrity(queryset):
    """Annotate each workspace with the integrity counts of its latest run,
    read from the database instead of loading every report."""
    latest_run = ExtraTaskInfo.objects.filter(workspace=OuterRef("pk")).order_by("-id")

    def latest(field):
        return Subquery(latest_run.values(field)[:1], output_field=JSONField())

    return queryset.annotate(
        integrity_migrated=latest("integrity_report__summary__migrated_files_count"),
        integrity_source=latest("integrity_report__summary__source_files_count"),
        integrity_sent=latest("integrity_report__summary__sent_files_count"),
        has_integrity_check_passed=Subquery(
            latest_run.values("has_integrity_check_passed")[:1]
        ),
    )


class WorkspacesViewset(viewsets.ReadOnlyModelViewSet):  # pylint: disable=too-many-ancestors
    """Viewset for Workspaces."""

    serializer_class = WorkspaceSerializer
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend]
    filterset_class = WorkspacesFilterSet

    def get_queryset(self):
        user = self.request.user
        # Stable pagination; the frontend groups workspaces by status itself.
        return (
            with_latest_integrity(user.workspaces.all())
            .prefetch_related(prefetch_migration_runs_by_relevance())
            .order_by(current_run_status(), Lower("title"))
        )

    @action(detail=True)
    def download_archive(self, request, *args, **kwargs):
        run = self.get_object().latest_migration_run("archive")
        if run is None or not run.destination_metadata.get(ARCHIVE_S3_KEY):
            raise NotFound("This workspace has no archive.")
        return Response({"url": ArchiveManager().get_download_url(run)})

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "destination",
                str,
                required=True,
                description="Name of the destination whose refused files are wanted.",
            )
        ]
    )
    @action(detail=True)
    def download_rejected_files(self, request, *args, **kwargs):
        workspace = self.get_object()
        try:
            destination = DestinationRegistry.get(
                request.query_params.get("destination", "")
            )
        except ValueError as error:
            raise ValidationError({"destination": str(error)}) from error
        url = RejectedFilesArchive.get_download_url(
            workspace.latest_migration_run(destination.name)
        )
        if url is None:
            raise NotFound("This destination refused no file in the last migration.")
        return Response({"url": url})

    @action(detail=True)
    def resana_error_details(self, request, *args, **kwargs):
        run = self._get_resana_run()
        backend = ResanaBackend()
        details = backend.get_error_details(run)
        job_data = backend.fetch_job(run)
        return Response({"details": details, "job": job_data})

    @action(detail=True)
    def resana_retry(self, request, *args, **kwargs):
        run = self._get_resana_run()
        backend = ResanaBackend()
        data = backend.retry_job(run)
        return Response({"data": data})

    def _get_resana_run(self) -> MigrationRun:
        run = self.get_object().latest_migration_run("resana")
        if run is None:
            raise NotFound("This workspace has no Resana migration.")
        return run
