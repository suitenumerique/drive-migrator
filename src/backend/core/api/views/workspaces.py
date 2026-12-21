"""Workspaces viewsets"""
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import JSONField, OuterRef, Subquery
from django.db.models.functions import Lower
from django.forms.fields import UUIDField
from django.utils import timezone

import structlog
from django_filters.rest_framework import DjangoFilterBackend, FilterSet
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from ...analytics import posthog_capture
from ...backends.destination import DestinationRegistry
from ...models import (
    ExtraTaskInfo,
    FeatureFlag,
    MigrationRun,
    Workspace,
    current_run_status,
    prefetch_migration_runs_by_relevance,
)
from ...processing.folder_helper import ARCHIVE_S3_KEY, ArchiveManager
from ...processing.rejected_files import RejectedFilesArchive
from ...services.migration_runs import start_migration_run
from ...sources.osmose.serializers import WorkspaceSerializer
from ...utils import is_feature
from .. import APIException
from ..filters import MultipleValueFilter
from ..permissions import IsAuthenticated
from .workspaces_process import WorkspacesProcessAPIView, push_workspace_task

logger = structlog.get_logger(__name__)


class WorkspacesFilterSet(FilterSet):
    """FilterSet for Workspaces."""

    id = MultipleValueFilter(field_class=UUIDField)

    class Meta:
        model = Workspace
        fields = ["id"]


def with_latest_integrity(queryset):
    """Annotate each workspace with the integrity counts of its latest run,
    read from the database instead of loading every report.

    A cleared run is hidden from its workspace: its report is left out too.
    """
    latest_run = (
        ExtraTaskInfo.objects.filter(workspace=OuterRef("pk"))
        .exclude(migration_run__status=MigrationRun.Status.CLEARED)
        .order_by("-id")
    )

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

    @action(detail=True, methods=["post"])
    def resume(self, request, *args, **kwargs):
        """Resume the failed Drive migration of the workspace where it stopped."""
        user = request.user
        workspace, failed = self._failed_run_to_relaunch(user)
        try:
            # Forced: the workspace may have been migrated before this failure.
            run = start_migration_run(
                workspace, failed.destination, user, force=True, resumed_from=failed
            )
        except (DjangoValidationError, IntegrityError) as exc:
            # Another launch of the same workspace won the race.
            raise APIException("WorkspaceAlreadyExporting") from exc
        push_workspace_task(run)
        logger.info(
            "migration_run_resumed",
            migration_run_id=str(run.id),
            resumed_run_id=str(failed.id),
            workspace_id=str(workspace.id),
        )
        posthog_capture("migration_resumed", user, run=run)
        return Response()

    @action(detail=True, methods=["post"])
    def restart(self, request, *args, **kwargs):
        """Start the failed Drive migration of the workspace over, from scratch:
        it neither reuses its Drive folder nor skips the files it migrated."""
        user = request.user
        workspace, failed = self._failed_run_to_relaunch(user)
        given_up = [failed, *failed.resumed_runs()]
        try:
            with transaction.atomic():
                # Cleared, kept as history: nothing is resumed from them.
                MigrationRun.objects.filter(
                    id__in=[run.id for run in given_up],
                    status=MigrationRun.Status.FAILURE,
                ).update(status=MigrationRun.Status.CLEARED, updated_at=timezone.now())
                # Forced: the workspace may have been migrated before this failure.
                run = start_migration_run(
                    workspace, failed.destination, user, force=True
                )
        except (DjangoValidationError, IntegrityError) as exc:
            # Another launch of the same workspace won the race: nothing cleared.
            raise APIException("WorkspaceAlreadyExporting") from exc
        push_workspace_task(run)
        logger.info(
            "migration_run_restarted",
            migration_run_id=str(run.id),
            cleared_run_ids=[str(given.id) for given in given_up],
            workspace_id=str(workspace.id),
        )
        posthog_capture("migration_restarted", user, run=run)
        return Response()

    def _failed_run_to_relaunch(self, user):
        """The workspace and its failed Drive run user may relaunch, after the
        checks of a launch. Raises when there is none."""
        for flag in (
            FeatureFlag.Name.ALLOW_NEW_TASKS,
            FeatureFlag.Name.RESUME_FAILED_MIGRATIONS,
        ):
            if not is_feature(flag, user):
                raise APIException("FeatureNotEnabled")
        workspace = self.get_object()
        failed = workspace.resumable_run(user)
        if failed is None:
            raise APIException("WorkspaceNotResumable")
        WorkspacesProcessAPIView().validation(
            user, {str(workspace.id): [failed.destination]}, [workspace]
        )
        return workspace, failed

    def _latest_run_of_request_user(self, destination, workspace=None):
        """The workspace's latest run to destination, refused to anyone but
        the user who launched it: the other animators share the workspace,
        not its exported files."""
        workspace = workspace or self.get_object()
        run = workspace.latest_migration_run(destination)
        if run is not None and run.user_id != self.request.user.id:
            logger.warning(
                "download_refused_not_run_user",
                workspace_id=str(workspace.id),
                run_id=run.id,
                destination=destination,
                user_id=str(self.request.user.id),
            )
            raise APIException("NotMigrationLauncher")
        return run

    @action(detail=True)
    def download_archive(self, request, *args, **kwargs):
        run = self._latest_run_of_request_user("archive")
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
            self._latest_run_of_request_user(destination.name, workspace)
        )
        if url is None:
            raise NotFound("This destination refused no file in the last migration.")
        return Response({"url": url})
