import logging

from django.conf import settings

import structlog
from django_celery_results.models import TaskResult
from requests.exceptions import RequestException
from rest_framework.response import Response
from rest_framework.views import APIView

from core.analytics import posthog_capture
from core.sources.osmose.serializers import WorkspaceSerializer

from ...backends.destination import AccountPolicy, DestinationRegistry
from ...destinations.drive.drive_backend import (
    DriveAuthMode,
    DriveUserExchangedTokenBackend,
    DriveUserTokenBackend,
    get_drive_auth_mode,
    uses_user_identity,
)
from ...destinations.resana.resana_backend import ResanaBackend
from ...models import ExtraTaskInfo, FeatureFlag, Workspace
from ...processing.tasks import export
from ...processing.token_status import log_token_status
from ...retrying_session import limited_retries
from ...sources.resana.token_manager import ResanaTokenExpired, ResanaTokenManager
from ...utils import is_feature
from .. import APIException
from ..destination_accounts import check_user_account
from ..serializers import UserSerializer

logger = logging.getLogger(__name__)


def migration_queue(workspace):
    """Return the dedicated queue of the workspace's organization, or None.

    None sends the task to the default queue of the shared workers. A queue
    no longer in CELERY_DEDICATED_QUEUES has no worker left: the task would
    stay pending forever, so it also falls back to the shared workers.
    """
    organization = workspace.organization
    if organization is None:
        # Personal spaces have no organization, and the user sync does not
        # always set it.
        logger.info(
            "Workspace %s has no organization, migrating on the shared workers",
            workspace.id,
        )
        return None
    if not organization.celery_queue:
        logger.info(
            "Organization %s has no dedicated queue, migrating workspace %s "
            "on the shared workers",
            organization.source_id,
            workspace.id,
        )
        return None
    queue = organization.celery_queue
    if queue not in settings.CELERY_DEDICATED_QUEUES:
        logger.warning(
            "Queue %s of organization %s is not in CELERY_DEDICATED_QUEUES, "
            "migrating workspace %s on the shared workers",
            queue,
            organization.source_id,
            workspace.id,
        )
        return None
    logger.info(
        "Migrating workspace %s of organization %s on queue %s",
        workspace.id,
        organization.source_id,
        queue,
    )
    return queue


def push_workspace_task(workspace, user):
    # Create Celery task.
    result = export.apply_async(
        kwargs={
            "data": {
                "workspace": WorkspaceSerializer(workspace).data,
                "user": UserSerializer(user).data,
            }
        },
        queue=migration_queue(workspace),
    )
    # Fetch task from db created by django-celery-results.
    db_result = TaskResult.objects.get(task_id=result.id)
    # Create extra task with information required for querying.
    extra_task = ExtraTaskInfo()
    extra_task.workspace = workspace
    extra_task.task_result = db_result
    extra_task.user = user
    # Bound by django_structlog in the logs of the request and of the task.
    # Cut to the field: it can come from the client's X-Request-ID header.
    request_id = structlog.contextvars.get_contextvars().get("request_id") or ""
    max_length = ExtraTaskInfo._meta.get_field("request_id").max_length  # noqa: SLF001
    extra_task.request_id = request_id[:max_length]
    extra_task.save()


class WorkspacesProcessAPIView(APIView):
    def create_export(self, user, workspace, types):
        if workspace.status != Workspace.Status.NONE:
            raise APIException("WorkspaceAlreadyExporting")

        # Set workspace status to pending.
        # IMPORTANT: Must be before the celery task creation because the
        # task use this data.
        workspace.migration_user = user
        for dest_name in types:
            workspace.set_destination_status(dest_name, Workspace.Status.PENDING)
        workspace.save()
        push_workspace_task(workspace, user)
        posthog_capture("migration_started", user, workspace=workspace)

    @staticmethod
    def ensure_drive_token(user):
        """Make sure the user's Drive token can be used or refreshed. With token
        exchange, exchange it now, so the migration has a token that outlives
        the ProConnect one."""
        try:
            with limited_retries(max_attempts=1):
                if get_drive_auth_mode() == DriveAuthMode.USER_EXCHANGED_TOKEN:
                    DriveUserExchangedTokenBackend(user).exchange()
                else:
                    DriveUserTokenBackend(user).get_token()
        except RequestException as exc:
            logger.warning("Could not refresh the Drive token: %s", exc)
            raise APIException("DestinationUnavailable") from exc
        except Exception as exc:  # noqa: BLE001
            raise APIException("DriveTokenRequired") from exc

    @staticmethod
    def ensure_resana_source_token(user):
        """Make sure the user's Resana session can be used or renewed."""
        try:
            ResanaTokenManager(user).ensure_offline_token()
        except ResanaTokenExpired as exc:
            raise APIException("ResanaTokenRequired") from exc
        except RequestException as exc:
            raise APIException("SourceUnavailable") from exc

    def validation(self, user, data, workspaces):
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

    def post(self, request):
        if not is_feature(FeatureFlag.Name.ALLOW_NEW_TASKS, request.user):
            raise APIException("FeatureNotEnabled")

        user = request.user

        data = request.data.get("workspaces")
        # This way we can check if the user has access to the workspaces
        workspaces = user.workspaces.filter(id__in=[*data])
        if len(workspaces) != len(data):
            raise APIException("WorkspaceNotFound")

        self.validation(user, data, workspaces)

        # user.workspaces
        for workspace in workspaces:
            types = data.get(str(workspace.id))
            self.create_export(user, workspace, types)
        return Response()
