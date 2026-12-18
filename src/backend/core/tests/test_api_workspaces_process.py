"""Tests for WorkspacesProcessAPIView.validation() — pre-flight checks."""

# pylint: disable=protected-access

from datetime import timedelta
from unittest.mock import ANY, MagicMock, patch

from django.db import IntegrityError
from django.test import override_settings
from django.utils import timezone

import jwt
import pytest
import requests
import structlog
from cryptography.fernet import Fernet
from django_celery_results.models import TaskResult
from rest_framework.test import APIClient

from core import factories
from core.api import APIException
from core.api.views import workspaces_process
from core.api.views.workspaces_process import (
    WorkspacesProcessAPIView,
    push_workspace_task,
)
from core.backends.destination import DestinationTokenExpired
from core.destinations.drive.backend import DriveDestinationBackend
from core.encryption import decrypt_token, encrypt_token
from core.factories import latest_token
from core.models import ExtraTaskInfo, MigrationRun, Token, Workspace
from core.retrying_session import _max_attempts_cap
from core.sources.resana.token_manager import ResanaTokenExpired

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True, name="drive_account_exists")
def fixture_drive_account_exists():
    """Users have a Drive account unless a test says otherwise (no Drive call)."""
    with patch.object(
        DriveDestinationBackend, "user_account_exists", return_value=True
    ) as mock_exists:
        yield mock_exists


def _make_view():
    return WorkspacesProcessAPIView()


def _workspace_data(workspace, dest_type):
    """Build the `data` dict expected by validation()."""
    return {str(workspace.id): [dest_type]}


def test_process_anonymous():
    """Anonymous users must not launch an export."""
    response = APIClient().post(
        "/api/v1.0/workspaces/process", {"workspaces": {}}, format="json"
    )
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Drive token pre-flight — synchronous refresh attempt
# ---------------------------------------------------------------------------


@override_settings(DRIVE_AUTH_MODE="user_token")
def test_drive_token_refresh_fails_raises_drive_token_required():
    """Expired session (refresh → 400) must surface as DriveTokenRequired, not 500."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory()

    view = _make_view()
    data = _workspace_data(workspace, "drive")

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend") as mock_cls:
        mock_cls.return_value.get_token.side_effect = DestinationTokenExpired()

        with pytest.raises(APIException) as exc_info:
            view.validation(user, data, [workspace])

    assert exc_info.value.detail["error_name"] == "DriveTokenRequired"


@override_settings(DRIVE_AUTH_MODE="user_token")
def test_drive_token_refresh_unreachable_raises_destination_unavailable():
    """A provider that cannot be reached does not send the user back to log in."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory()

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend") as mock_cls:
        mock_cls.return_value.get_token.side_effect = requests.ConnectionError()

        with pytest.raises(APIException) as exc_info:
            _make_view().validation(
                user, _workspace_data(workspace, "drive"), [workspace]
            )

    assert exc_info.value.detail["error_name"] == "DestinationUnavailable"


@override_settings(DRIVE_AUTH_MODE="user_token")
def test_drive_token_refresh_succeeds_no_exception():
    """Valid (or refreshable) token must not raise — and get_token is called."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory()

    view = _make_view()
    data = _workspace_data(workspace, "drive")

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend") as mock_cls:
        mock_instance = MagicMock()
        mock_instance.get_token.return_value = "fresh-access-token"
        mock_cls.return_value = mock_instance

        view.validation(user, data, [workspace])  # must not raise

    mock_cls.assert_called_once_with(user)
    mock_instance.get_token.assert_called_once()


@override_settings(DRIVE_AUTH_MODE="user_exchanged_token")
def test_drive_token_exchange_runs_once_at_launch():
    """With token exchange, launching a migration to Drive exchanges the token."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory()

    with (
        patch(
            "core.api.views.workspaces_process.DriveUserExchangedTokenBackend"
        ) as mock_cls,
        patch("core.api.views.workspaces_process.DriveUserTokenBackend") as mock_raw,
    ):
        _make_view().validation(user, _workspace_data(workspace, "drive"), [workspace])

    (called_user, token), _ = mock_cls.call_args
    assert called_user == user
    # A new Token for this launch, saved by the exchange.
    assert token.backend == Token.Backend.DRIVE_EXCHANGED
    assert token._state.adding  # pylint: disable=protected-access
    mock_cls.return_value.exchange.assert_called_once_with()
    mock_raw.assert_not_called()


@pytest.mark.parametrize(
    "error, error_name",
    [
        (DestinationTokenExpired(), "DriveTokenRequired"),
        (requests.ConnectionError(), "DestinationUnavailable"),
        (requests.HTTPError(), "DestinationUnavailable"),
    ],
)
@override_settings(DRIVE_AUTH_MODE="user_exchanged_token")
def test_drive_token_exchange_failure_is_mapped(error, error_name):
    """A refused ProConnect token sends the user back to log in; an unreachable
    or misconfigured Menshen does not."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory()

    with patch(
        "core.api.views.workspaces_process.DriveUserExchangedTokenBackend"
    ) as mock_cls:
        mock_cls.return_value.exchange.side_effect = error

        with pytest.raises(APIException) as exc_info:
            _make_view().validation(
                user, _workspace_data(workspace, "drive"), [workspace]
            )

    assert exc_info.value.detail["error_name"] == error_name


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_drive_service_account_mode_skips_token_check():
    """DRIVE_AUTH_MODE=service_account → DriveUserTokenBackend never instantiated."""
    user = factories.UserFactory(oidc_access_token="", oidc_refresh_token="")
    workspace = factories.WorkspaceFactory()

    view = _make_view()
    data = _workspace_data(workspace, "drive")

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend") as mock_cls:
        view.validation(user, data, [workspace])  # must not raise

    mock_cls.assert_not_called()


@override_settings(DRIVE_AUTH_MODE="user_token")
def test_no_drive_destination_skips_token_check():
    """Drive check is skipped when no workspace targets drive."""
    user = factories.UserFactory(oidc_access_token="", oidc_refresh_token="")
    workspace = factories.WorkspaceFactory(source_type="osmose")

    view = _make_view()
    data = _workspace_data(workspace, "resana")

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend") as mock_cls:
        with patch("core.api.views.workspaces_process.ResanaBackend") as mock_resana:
            mock_resana.return_value.fetch_user.return_value = {"id": "u1"}
            view.validation(user, data, [workspace])  # must not raise

    mock_cls.assert_not_called()


# ---------------------------------------------------------------------------
# Resana source token pre-flight
# ---------------------------------------------------------------------------


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_resana_source_token_refused_raises_resana_token_required():
    """A Resana session that cannot be renewed must raise ResanaTokenRequired."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="resana")

    view = _make_view()
    data = _workspace_data(workspace, "drive")

    with patch("core.api.views.workspaces_process.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.ensure_offline_token.side_effect = ResanaTokenExpired()

        with pytest.raises(APIException) as exc_info:
            view.validation(user, data, [workspace])

    assert exc_info.value.detail["error_name"] == "ResanaTokenRequired"


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_resana_source_token_unreachable_raises_source_unavailable():
    """A Resana auth service that cannot be reached does not send the user back to log in."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="resana")

    with patch("core.api.views.workspaces_process.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.ensure_offline_token.side_effect = (
            requests.ConnectionError()
        )

        with pytest.raises(APIException) as exc_info:
            _make_view().validation(
                user, _workspace_data(workspace, "drive"), [workspace]
            )

    assert exc_info.value.detail["error_name"] == "SourceUnavailable"


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_resana_source_token_valid_does_not_raise():
    """A valid (or renewable) Resana session must not raise, and is checked."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="resana")

    view = _make_view()
    data = _workspace_data(workspace, "drive")

    with patch("core.api.views.workspaces_process.ResanaTokenManager") as mock_tm:
        view.validation(user, data, [workspace])  # must not raise

    mock_tm.assert_called_once_with(user)
    mock_tm.return_value.ensure_offline_token.assert_called_once()


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_refused_resana_session_creates_no_task():
    """A refused launch neither queues a task nor sets the workspace to pending."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="resana")
    user.workspaces.add(workspace)
    client = APIClient()
    client.force_login(user)

    with (
        patch("core.api.views.workspaces_process.ResanaTokenManager") as mock_tm,
        patch("core.api.views.workspaces_process.export") as mock_export,
    ):
        mock_tm.return_value.ensure_offline_token.side_effect = ResanaTokenExpired()
        response = client.post(
            "/api/v1.0/workspaces/process",
            {"workspaces": _workspace_data(workspace, "drive")},
            format="json",
        )

    assert response.json()["error_name"] == "ResanaTokenRequired"
    mock_export.delay.assert_not_called()
    assert not MigrationRun.objects.filter(workspace=workspace).exists()


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_never_connected_resana_user_raises_resana_token_required():
    """A user who never logged in to Resana must raise ResanaTokenRequired."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="resana")

    with pytest.raises(APIException) as exc_info:
        _make_view().validation(user, _workspace_data(workspace, "drive"), [workspace])

    assert exc_info.value.detail["error_name"] == "ResanaTokenRequired"


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_resana_keycloak_server_error_raises_source_unavailable():
    """A Keycloak 5xx keeps the tokens and asks the user to try again later."""
    user = factories.UserFactory(
        resana_access_token=encrypt_token("old-access"),
        resana_refresh_token=encrypt_token("old-offline"),
        resana_token_expires_at=timezone.now() - timedelta(hours=1),
    )
    workspace = factories.WorkspaceFactory(source_type="resana")
    http_error = requests.HTTPError("503 Service Unavailable")
    http_error.response = MagicMock(status_code=503)

    with patch(
        "core.sources.resana.token_manager.refresh_offline_token",
        side_effect=http_error,
    ):
        with pytest.raises(APIException) as exc_info:
            _make_view().validation(
                user, _workspace_data(workspace, "drive"), [workspace]
            )

    assert exc_info.value.detail["error_name"] == "SourceUnavailable"
    user.refresh_from_db()
    assert decrypt_token(latest_token(user, "resana").refresh_token) == "old-offline"


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_resana_offline_token_refused_clears_tokens():
    """Keycloak refusing the offline token clears the tokens and asks to log in again."""
    user = factories.UserFactory(
        resana_access_token=encrypt_token("old-access"),
        resana_refresh_token=encrypt_token("old-offline"),
        resana_token_expires_at=timezone.now() - timedelta(hours=1),
    )
    workspace = factories.WorkspaceFactory(source_type="resana")
    http_error = requests.HTTPError("400 Bad Request")
    http_error.response = MagicMock(status_code=400)

    with patch(
        "core.sources.resana.token_manager.refresh_offline_token",
        side_effect=http_error,
    ):
        with pytest.raises(APIException) as exc_info:
            _make_view().validation(
                user, _workspace_data(workspace, "drive"), [workspace]
            )

    assert exc_info.value.detail["error_name"] == "ResanaTokenRequired"
    user.refresh_from_db()
    assert not latest_token(user, "resana").access_token
    assert not latest_token(user, "resana").refresh_token


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_dead_resana_offline_token_raises_resana_token_required():
    """An offline token past its idle deadline sends the user back to log in
    at launch, even though the access token is still valid for a while."""
    expired_offline = jwt.encode(
        {
            "typ": "Offline",
            "exp": int((timezone.now() - timedelta(minutes=30)).timestamp()),
        },
        "test-secret-long-enough-for-hs256",
        algorithm="HS256",
    )
    user = factories.UserFactory(
        resana_access_token=encrypt_token("current-access"),
        resana_refresh_token=encrypt_token(expired_offline),
        resana_token_expires_at=timezone.now() + timedelta(hours=1),
    )
    workspace = factories.WorkspaceFactory(source_type="resana")
    http_error = requests.HTTPError("400 Bad Request")
    http_error.response = MagicMock(status_code=400)

    with patch(
        "core.sources.resana.token_manager.refresh_offline_token",
        side_effect=http_error,
    ):
        with pytest.raises(APIException) as exc_info:
            _make_view().validation(
                user, _workspace_data(workspace, "drive"), [workspace]
            )

    assert exc_info.value.detail["error_name"] == "ResanaTokenRequired"


@override_settings(DRIVE_AUTH_MODE="service_account")
def test_unreadable_resana_token_raises_resana_token_required():
    """A token encrypted with another key is cleared and the user logs in again."""
    other_key = Fernet(Fernet.generate_key())
    user = factories.UserFactory(
        resana_access_token=other_key.encrypt(b"old-access").decode(),
        resana_refresh_token=other_key.encrypt(b"old-offline").decode(),
        resana_token_expires_at=timezone.now() + timedelta(hours=1),
    )
    workspace = factories.WorkspaceFactory(source_type="resana")

    with pytest.raises(APIException) as exc_info:
        _make_view().validation(user, _workspace_data(workspace, "drive"), [workspace])

    assert exc_info.value.detail["error_name"] == "ResanaTokenRequired"
    user.refresh_from_db()
    assert not latest_token(user, "resana").access_token
    assert not latest_token(user, "resana").refresh_token


def test_non_resana_source_skips_token_check():
    """source_type != resana must not trigger ResanaTokenManager."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="osmose")

    view = _make_view()
    data = _workspace_data(workspace, "drive")

    with patch("core.api.views.workspaces_process.ResanaTokenManager") as mock_tm:
        with patch("core.api.views.workspaces_process.DriveUserTokenBackend"):
            view.validation(user, data, [workspace])

    mock_tm.assert_not_called()


# ---------------------------------------------------------------------------
# Token status logged before the pre-flight checks
# ---------------------------------------------------------------------------


@override_settings(DRIVE_AUTH_MODE="user_token")
def test_validation_logs_token_status_before_failing_check():
    """The tokens are logged as found, even when a check then refuses the launch."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="resana")

    view = _make_view()
    data = _workspace_data(workspace, "drive")

    with (
        patch("core.api.views.workspaces_process.log_token_status") as mock_log,
        patch("core.api.views.workspaces_process.DriveUserTokenBackend"),
        patch("core.api.views.workspaces_process.ResanaTokenManager") as mock_tm,
    ):
        mock_tm.return_value.ensure_offline_token.side_effect = ResanaTokenExpired()

        with pytest.raises(APIException):
            view.validation(user, data, [workspace])

    mock_log.assert_called_once_with(
        ANY, "Before migration launch", user, resana=True, drive=True
    )


def test_validation_logs_no_token_for_unused_services():
    """Neither Resana nor Drive tokens are flagged when the migration doesn't use them."""
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="osmose")

    view = _make_view()
    data = _workspace_data(workspace, "resana")

    with (
        patch("core.api.views.workspaces_process.log_token_status") as mock_log,
        patch("core.api.views.workspaces_process.ResanaBackend") as mock_resana,
    ):
        mock_resana.return_value.fetch_user.return_value = {"id": "u1"}
        view.validation(user, data, [workspace])

    mock_log.assert_called_once_with(
        ANY, "Before migration launch", user, resana=False, drive=False
    )


# ---------------------------------------------------------------------------
# Destination user account pre-flight
# ---------------------------------------------------------------------------


@override_settings(DRIVE_AUTH_MODE="user_token", DRIVE_ACCOUNT_POLICY="user_created")
def test_missing_drive_account_raises_account_not_found(drive_account_exists):
    """A user who never logged in to Drive cannot start a Drive migration."""
    drive_account_exists.return_value = False
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="osmose")

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend"):
        with pytest.raises(APIException) as exc_info:
            _make_view().validation(
                user, _workspace_data(workspace, "drive"), [workspace]
            )

    assert exc_info.value.detail["error_name"] == "AccountNotFound"
    drive_account_exists.assert_called_once_with(user)


@override_settings(DRIVE_AUTH_MODE="user_token", DRIVE_ACCOUNT_POLICY="auto_created")
def test_auto_created_drive_account_is_not_checked(drive_account_exists):
    """Drive creating the account itself, its absence does not block."""
    drive_account_exists.return_value = False
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="osmose")

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend"):
        _make_view().validation(
            user, _workspace_data(workspace, "drive"), [workspace]
        )  # must not raise

    drive_account_exists.assert_not_called()


@override_settings(DRIVE_AUTH_MODE="user_token", DRIVE_ACCOUNT_POLICY="user_created")
@pytest.mark.parametrize(
    "error, error_name",
    [
        (DestinationTokenExpired(), "DriveTokenRequired"),
        (requests.ConnectionError(), "DestinationUnavailable"),
    ],
)
def test_failed_account_check_raises_a_named_error(
    drive_account_exists, error, error_name
):
    """A check that cannot conclude is reported, not turned into a server error."""
    drive_account_exists.side_effect = error
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="osmose")

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend"):
        with pytest.raises(APIException) as exc_info:
            _make_view().validation(
                user, _workspace_data(workspace, "drive"), [workspace]
            )

    assert exc_info.value.detail["error_name"] == error_name


@override_settings(DRIVE_AUTH_MODE="user_token", DRIVE_ACCOUNT_POLICY="user_created")
def test_account_check_tries_the_destination_once(drive_account_exists):
    """Inside the web request, the account check is not retried."""
    drive_account_exists.side_effect = lambda user: _max_attempts_cap.get() == 1
    user = factories.UserFactory()
    workspace = factories.WorkspaceFactory(source_type="osmose")

    with patch("core.api.views.workspaces_process.DriveUserTokenBackend"):
        _make_view().validation(
            user, _workspace_data(workspace, "drive"), [workspace]
        )  # must not raise: the check only passes under the cap


# ---------------------------------------------------------------------------
# Launch: one MigrationRun per workspace
# ---------------------------------------------------------------------------


@pytest.fixture(name="queued_tasks")
def fixture_queued_tasks(monkeypatch):
    """Replace the export task: record the data it is queued with."""
    queued = []

    def delay(data):
        task_id = f"task-{len(queued)}"
        TaskResult.objects.create(task_id=task_id)
        queued.append(data)
        return MagicMock(id=task_id)

    monkeypatch.setattr(
        "core.api.views.workspaces_process.export", MagicMock(delay=delay)
    )
    return queued


def _launch(user, data):
    client = APIClient()
    client.force_login(user)
    return client.post(
        "/api/v1.0/workspaces/process", {"workspaces": data}, format="json"
    )


def _owned_workspace(user):
    workspace = factories.WorkspaceFactory(source_type="osmose")
    user.workspaces.add(workspace)
    return workspace


def test_launch_starts_a_run_and_queues_its_task(queued_tasks):
    """A launch creates the PENDING run of the workspace towards the requested
    destination, queues its export and links the task to it."""
    user = factories.UserFactory()
    workspace = _owned_workspace(user)

    response = _launch(user, {str(workspace.id): ["archive"]})

    assert response.status_code == 200
    run = MigrationRun.objects.get(workspace=workspace)
    assert run.status == MigrationRun.Status.PENDING
    assert run.destination == "archive"
    assert run.user == user
    assert queued_tasks == [
        {
            "migration_run": {"id": str(run.id)},
            "workspace": {"id": str(workspace.id)},
            "user": {"id": str(user.id)},
        }
    ]
    task_info = ExtraTaskInfo.objects.get(task_result__task_id="task-0")
    assert task_info.migration_run == run
    assert task_info.workspace == workspace
    assert task_info.user == user


@pytest.mark.parametrize(
    "destinations", [[], ["archive", "drive"], ["unknown"], "archive"]
)
def test_launch_needs_exactly_one_known_destination(queued_tasks, destinations):
    """A workspace is migrated to one destination per run."""
    user = factories.UserFactory()
    workspace = _owned_workspace(user)

    response = _launch(user, {str(workspace.id): destinations})

    assert response.status_code == 400
    assert not MigrationRun.objects.exists()
    assert not queued_tasks


@pytest.mark.parametrize(
    "status",
    [
        MigrationRun.Status.PENDING,
        MigrationRun.Status.PROCESSING,
        MigrationRun.Status.SUCCESS,
        MigrationRun.Status.FAILURE,
    ],
)
def test_launch_refuses_a_workspace_shown_with_a_run(queued_tasks, status):
    """A workspace with a run not cleared, finished or not, is not relaunched."""
    user = factories.UserFactory()
    workspace = _owned_workspace(user)
    factories.MigrationRunFactory(workspace=workspace, status=status)

    response = _launch(user, {str(workspace.id): ["archive"]})

    assert response.json()["error_name"] == "WorkspaceAlreadyExporting"
    assert MigrationRun.objects.filter(workspace=workspace).count() == 1
    assert not queued_tasks


def test_launch_after_cleared_runs_starts_a_new_run(queued_tasks):
    """Cleared runs are history: the workspace can be migrated again."""
    user = factories.UserFactory()
    workspace = _owned_workspace(user)
    factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.CLEARED
    )

    response = _launch(user, {str(workspace.id): ["archive"]})

    assert response.status_code == 200
    assert workspace.current_migration_run().status == MigrationRun.Status.PENDING
    assert len(queued_tasks) == 1


def test_launch_losing_the_race_to_another_launch_is_refused(queued_tasks, monkeypatch):
    """A launch that saw no run, while another launch of the same workspace
    started one meanwhile, is refused and queues nothing."""
    user = factories.UserFactory()
    workspace = _owned_workspace(user)
    winner = factories.MigrationRunFactory(
        workspace=workspace, status=MigrationRun.Status.PENDING
    )
    monkeypatch.setattr(Workspace, "current_migration_run", lambda _self: None)

    response = _launch(user, {str(workspace.id): ["archive"]})

    assert response.json()["error_name"] == "WorkspaceAlreadyExporting"
    assert list(MigrationRun.objects.filter(workspace=workspace)) == [winner]
    assert not queued_tasks


def test_launch_refused_by_the_database_constraint(queued_tasks, monkeypatch):
    """Two launches past the validation at once: the one the unique constraint
    refuses is answered as already exporting."""
    user = factories.UserFactory()
    workspace = _owned_workspace(user)

    def start(*_args, **_kwargs):
        raise IntegrityError("uniq_migration_run_in_progress")

    monkeypatch.setattr(workspaces_process, "start_migration_run", start)

    response = _launch(user, {str(workspace.id): ["archive"]})

    assert response.json()["error_name"] == "WorkspaceAlreadyExporting"
    assert not queued_tasks


# ---------------------------------------------------------------------------
# Launch — the run keeps the request_id of its logs
# ---------------------------------------------------------------------------


def _push_with_request_id(monkeypatch, request_id):
    """Launch a run, the export task replaced by its pending TaskResult."""
    task_result = factories.TaskResultFactory()
    export = MagicMock()
    export.delay.return_value.id = task_result.task_id
    monkeypatch.setattr("core.api.views.workspaces_process.export", export)
    run = factories.MigrationRunFactory()
    structlog.contextvars.clear_contextvars()
    if request_id:
        structlog.contextvars.bind_contextvars(request_id=request_id)
    try:
        push_workspace_task(run)
    finally:
        structlog.contextvars.clear_contextvars()
    return ExtraTaskInfo.objects.get(task_result=task_result)


def test_launch_keeps_the_request_id_of_the_logs(monkeypatch):
    """Every run keeps the request_id bound in its logs, to search them."""
    assert _push_with_request_id(monkeypatch, "req-123").request_id == "req-123"


def test_launch_without_request_id_keeps_it_empty(monkeypatch):
    """A run launched outside a web request has no request_id to keep."""
    assert _push_with_request_id(monkeypatch, None).request_id == ""


def test_launch_cuts_a_too_long_request_id(monkeypatch):
    """The request_id can come from the client: a long one must not fail the
    launch once its task is queued."""
    extra_task = _push_with_request_id(monkeypatch, "r" * 300)

    assert extra_task.request_id == "r" * 255
