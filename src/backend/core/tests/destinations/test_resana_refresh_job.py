"""Tests for ResanaBackend.refresh_job()'s completion email behavior."""

from unittest.mock import patch

import pytest

from core import factories
from core.destinations.resana.resana_backend import ResanaBackend
from core.models import MigrationRun

pytestmark = pytest.mark.django_db


def _make_run():
    """A Resana run whose import job is running."""
    return factories.MigrationRunFactory(
        destination="resana",
        status=MigrationRun.Status.PROCESSING,
        destination_metadata={"job_id": "job-1"},
    )


def test_refresh_job_sends_ready_mail_on_completed():
    """refresh_job() sends a 'resana_ready' migration mail when the job completed."""
    run = _make_run()

    with (
        patch.object(
            ResanaBackend,
            "fetch_job",
            return_value={
                "status": "completed",
                "numberOfFilesSuccess": 10,
                "numberOfFilesError": 0,
            },
        ),
        patch("core.destinations.resana.resana_backend.MailsManager") as mock_mails_cls,
    ):
        ResanaBackend().refresh_job(run)

    mock_send = mock_mails_cls.return_value.send_migration_mail
    mock_send.assert_called_once()
    args, kwargs = mock_send.call_args
    assert args[:3] == (run.user, run, "resana_ready")
    assert str(args[3]["title"])
    assert args[3]["url"] == "https://resana.numerique.gouv.fr/public/"
    assert kwargs == {}
    run.refresh_from_db()
    assert run.status == MigrationRun.Status.SUCCESS


def test_refresh_job_sends_ready_errors_mail_on_failed():
    """refresh_job() sends a 'resana_ready_errors' migration mail when the job failed."""
    run = _make_run()

    with (
        patch.object(
            ResanaBackend,
            "fetch_job",
            return_value={
                "status": "failed",
                "numberOfFilesSuccess": 0,
                "numberOfFilesError": 10,
            },
        ),
        patch("core.destinations.resana.resana_backend.MailsManager") as mock_mails_cls,
    ):
        ResanaBackend().refresh_job(run)

    mock_send = mock_mails_cls.return_value.send_migration_mail
    mock_send.assert_called_once()
    args, kwargs = mock_send.call_args
    assert args[:3] == (run.user, run, "resana_ready_errors")
    assert str(args[3]["title"])
    assert args[3]["url"] == "https://resana.numerique.gouv.fr/public/"
    assert kwargs == {}
    run.refresh_from_db()
    assert run.status == MigrationRun.Status.SUCCESS


def test_refresh_job_sends_no_mail_while_job_still_running():
    """refresh_job() does not send any mail while the job is still in progress."""
    run = _make_run()

    with (
        patch.object(
            ResanaBackend,
            "fetch_job",
            return_value={
                "status": "running",
                "numberOfFilesSuccess": 3,
                "numberOfFilesError": 0,
            },
        ),
        patch("core.destinations.resana.resana_backend.MailsManager") as mock_mails_cls,
    ):
        ResanaBackend().refresh_job(run)

    mock_mails_cls.return_value.send_migration_mail.assert_not_called()
    run.refresh_from_db()
    assert run.status == MigrationRun.Status.PROCESSING
    assert run.destination_metadata == {
        "job_id": "job-1",
        "files_success": 3,
        "files_error": 0,
    }


def test_refresh_job_leaves_a_run_cleared_meanwhile(monkeypatch):
    """A run cleared while its job ran stays cleared once the job is over."""
    run = _make_run()
    MigrationRun.objects.filter(id=run.id).update(status=MigrationRun.Status.CLEARED)
    monkeypatch.setattr(
        ResanaBackend,
        "fetch_job",
        lambda _self, _run: {
            "status": "completed",
            "numberOfFilesSuccess": 1,
            "numberOfFilesError": 0,
        },
    )
    monkeypatch.setattr(
        "core.destinations.resana.resana_backend.MailsManager.send_migration_mail",
        lambda *_args: None,
    )

    ResanaBackend().refresh_job(run)

    run.refresh_from_db()
    assert run.status == MigrationRun.Status.CLEARED
