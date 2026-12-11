"""Management commands acting on migration runs."""

import io

from django.core.management import call_command
from django.utils import timezone

import pytest

from core import factories
from core.models import MigrationRun

pytestmark = pytest.mark.django_db


def test_refresh_resana_jobs_polls_the_resana_runs_with_a_job(monkeypatch):
    """Only Resana runs whose job was submitted, and still running, are polled."""
    polled = []
    monkeypatch.setattr(
        "core.management.commands.refresh_resana_jobs.ResanaBackend.refresh_job",
        lambda _self, run: polled.append(run),
    )
    running = factories.MigrationRunFactory(
        destination="resana",
        status=MigrationRun.Status.PROCESSING,
        destination_metadata={"job_id": "job-1"},
    )
    # Still in the export task: no job yet.
    factories.MigrationRunFactory(
        destination="resana", status=MigrationRun.Status.PROCESSING
    )
    factories.MigrationRunFactory(
        destination="resana",
        status=MigrationRun.Status.SUCCESS,
        destination_metadata={"job_id": "job-2"},
    )
    factories.MigrationRunFactory(
        destination="drive",
        status=MigrationRun.Status.PROCESSING,
        destination_metadata={"job_id": "job-3"},
    )

    call_command("refresh_resana_jobs")

    assert polled == [running]


def test_set_workspaces_status_none_clears_every_run():
    """Every workspace shows no run afterwards; the runs stay as history."""
    runs = [
        factories.MigrationRunFactory(status=status)
        for status in (
            MigrationRun.Status.PENDING,
            MigrationRun.Status.SUCCESS,
            MigrationRun.Status.FAILURE,
        )
    ]

    before = timezone.now()
    out = io.StringIO()

    call_command("set_workspaces_status_none", stdout=out)

    assert set(MigrationRun.objects.values_list("status", flat=True)) == {
        MigrationRun.Status.CLEARED
    }
    assert all(run.workspace.current_migration_run() is None for run in runs)
    assert not MigrationRun.objects.filter(updated_at__lt=before).exists()
    assert out.getvalue() == "3 run(s) cleared, 1 in progress\n"
