import logging

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.db.models import QuerySet

import structlog
from django_celery_results.models import TaskResult
from requests.exceptions import RequestException
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.analytics import posthog_capture

from ...backends.destination import AccountPolicy, DestinationRegistry
from ...destinations.drive.drive_backend import (
    DriveAuthMode,
    DriveUserExchangedTokenBackend,
    DriveUserTokenBackend,
    get_drive_auth_mode,
    uses_user_identity,
)
from ...destinations.resana.resana_backend import ResanaBackend
from ...models import ExtraTaskInfo, FeatureFlag, MigrationRun, Token, User, Workspace
from ...processing.tasks import export
from ...processing.token_status import log_token_status
from ...retrying_session import limited_retries
from ...services.migration_runs import start_migration_run
from ...sources.resana.token_manager import ResanaTokenExpired, ResanaTokenManager
from ...utils import is_feature
from .. import APIException
from ..destination_accounts import check_user_account
from ..permissions import IsAuthenticated

logger = logging.getLogger(__name__)


def push_workspace_task(run: MigrationRun) -> None:
    """Queue the export task of a PENDING run."""
    result = export.delay(
        data={
            "migration_run": {"id": str(run.id)},
            # The format of the tasks queued before MigrationRun: the export
            # task reads the workspace only without a run (see _get_run).
            "workspace": {"id": str(run.workspace_id)},
            "user": {"id": str(run.user_id)},
        }
    )
    # Fetch task from db created by django-celery-results.
    db_result = TaskResult.objects.get(task_id=result.id)
    # Create extra task with information required for querying.
    # Bound by django_structlog in the logs of the request and of the task.
    # Cut to the field: it can come from the client's X-Request-ID header.
    request_id = structlog.contextvars.get_contextvars().get("request_id") or ""
    max_length = ExtraTaskInfo._meta.get_field("request_id").max_length  # noqa: SLF001
    ExtraTaskInfo.objects.create(
        workspace=run.workspace,
        migration_run=run,
        task_result=db_result,
        user=run.user,
        request_id=request_id[:max_length],
    )


class WorkspacesProcessAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def create_export(self, user: User, workspace: Workspace, destination: str) -> None:
        # A workspace shown with a run, finished or not, is not migrated again.
        if workspace.current_migration_run() is not None:
            raise APIException("WorkspaceAlreadyExporting")
        try:
            run = start_migration_run(workspace, destination, user)
        except (DjangoValidationError, IntegrityError) as exc:
            # Another launch of the same workspace won the race.
            raise APIException("WorkspaceAlreadyExporting") from exc
        push_workspace_task(run)
        posthog_capture("migration_started", user, run=run)

    @staticmethod
    def ensure_drive_token(user: User) -> None:
        """Make sure the user's Drive token can be used or refreshed. With token
        exchange, exchange it now, so the migration has a token that outlives
        the ProConnect one."""
        try:
            with limited_retries(max_attempts=1):
                if get_drive_auth_mode() == DriveAuthMode.USER_EXCHANGED_TOKEN:
                    # A new Token, which the run started next keeps.
                    DriveUserExchangedTokenBackend(
                        user, Token(user=user, backend=Token.Backend.DRIVE_EXCHANGED)
                    ).exchange()
                else:
                    DriveUserTokenBackend(user).get_token()
        except RequestException as exc:
            logger.warning("Could not refresh the Drive token: %s", exc)
            raise APIException("DestinationUnavailable") from exc
        except Exception as exc:  # noqa: BLE001
            raise APIException("DriveTokenRequired") from exc

    @staticmethod
    def ensure_resana_source_token(user: User) -> None:
        """Make sure the user's Resana session can be used or renewed."""
        try:
            ResanaTokenManager(user).ensure_offline_token()
        except ResanaTokenExpired as exc:
            raise APIException("ResanaTokenRequired") from exc
        except RequestException as exc:
            raise APIException("SourceUnavailable") from exc

    def validation(
        self, user: User, data: dict[str, list[str]], workspaces: QuerySet[Workspace]
    ) -> None:
        """
        Here we want to make sure the user exist on Resana if we are going to export to Resana at least one workspace.
        """
        check_resana_user = False
        check_drive_token = False
        check_resana_source_token = False
        for workspace in workspaces:
            types = data.get(str(workspace.id))
            if "resana" in types:
                check_resana_user = True
            if "drive" in types:
                check_drive_token = True
            if workspace.source_type == "resana":
                check_resana_source_token = True

        log_token_status(
            logger,
            "Before migration launch",
            user,
            resana=check_resana_source_token,
            drive=check_drive_token,
        )

        if check_resana_user:
            resana_backend = ResanaBackend()
            resana_user = resana_backend.fetch_user(user)
            if not resana_user:
                raise APIException("ResanaUserNotFound")

        if check_drive_token and uses_user_identity():
            self.ensure_drive_token(user)

        if check_resana_source_token:
            self.ensure_resana_source_token(user)

        # Without the account, the destination refuses the run on its first call.
        dest_names = {
            name for workspace in workspaces for name in data.get(str(workspace.id))
        }
        for dest in DestinationRegistry.get_all():
            if (
                dest.name in dest_names
                and dest.get_account_policy() == AccountPolicy.USER_CREATED
                and not check_user_account(dest, user)
            ):
                raise APIException("AccountNotFound")

    @staticmethod
    def get_destination(types) -> str:
        """The single destination requested for a workspace.

        A workspace is migrated to one destination per run.
        """
        if (
            not isinstance(types, list)
            or len(types) != 1
            or types[0] not in DestinationRegistry.get_names()
        ):
            raise ValidationError(
                {"workspaces": "Each workspace needs exactly one known destination."}
            )
        return types[0]

    def post(self, request: Request) -> Response:
        if not is_feature(FeatureFlag.Name.ALLOW_NEW_TASKS, request.user):
            raise APIException("FeatureNotEnabled")

        user = request.user

        data = request.data.get("workspaces")
        # This way we can check if the user has access to the workspaces
        workspaces = user.workspaces.filter(id__in=[*data])
        if len(workspaces) != len(data):
            raise APIException("WorkspaceNotFound")

        destinations = {
            workspace.id: self.get_destination(data.get(str(workspace.id)))
            for workspace in workspaces
        }
        self.validation(user, data, workspaces)

        for workspace in workspaces:
            self.create_export(user, workspace, destinations[workspace.id])
        return Response()
