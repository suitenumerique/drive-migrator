"""Tests for the PostHog analytics helper."""

from unittest.mock import patch

from django.test import override_settings

import pytest

from core import factories
from core.analytics import local_files_stats, posthog_capture, workspaces_counts
from core.models import MigrationRun

pytestmark = pytest.mark.django_db


@override_settings(POSTHOG_KEY=None)
@patch("core.analytics.posthog.capture")
def test_posthog_capture_noop_without_key(capture):
    posthog_capture("event", factories.UserFactory(), {"a": 1})
    capture.assert_not_called()


@override_settings(POSTHOG_KEY="key")
@patch("core.analytics.posthog.capture")
def test_posthog_capture_with_run(capture):
    user = factories.UserFactory(email="user@example.com")
    run = factories.MigrationRunFactory(destination="drive")
    workspace = run.workspace
    posthog_capture("event", user, {"a": 1}, run=run)
    capture.assert_called_once_with(
        "event",
        distinct_id="user@example.com",
        properties={
            "a": 1,
            "workspace_id": str(workspace.id),
            "destinations": ["drive"],
        },
    )


@override_settings(POSTHOG_KEY="key")
def test_posthog_capture_with_a_run_copied_without_destination(monkeypatch):
    """A run copied from before MigrationRun has no destination to report."""
    captured = []
    monkeypatch.setattr(
        "core.analytics.posthog.capture",
        lambda *_args, **kwargs: captured.append(kwargs["properties"]),
    )
    run = factories.MigrationRunFactory(destination="")

    posthog_capture("event", factories.UserFactory(), run=run)

    assert captured[0]["destinations"] == []


def test_local_files_stats(tmp_path):
    (tmp_path / "report.PDF").write_bytes(b"%PDF-1.4\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "notes.txt").write_text("hello")
    (tmp_path / "sub" / "README").write_text("hi")
    (tmp_path / "sub" / "other.txt").write_text("world!")
    assert local_files_stats(str(tmp_path)) == {
        "workspace_size_bytes": 22,
        "file_types": [
            {"extension": "", "mime_type": "text/plain", "count": 1, "size_bytes": 2},
            {
                "extension": ".pdf",
                "mime_type": "application/pdf",
                "count": 1,
                "size_bytes": 9,
            },
            {
                "extension": ".txt",
                "mime_type": "text/plain",
                "count": 2,
                "size_bytes": 11,
            },
        ],
    }


def test_local_files_stats_without_folder(tmp_path):
    assert not local_files_stats(str(tmp_path / "missing"))


def test_workspaces_counts():
    user = factories.UserFactory()
    cleared = factories.MigrationRunFactory(status=MigrationRun.Status.CLEARED)
    user.workspaces.add(
        factories.WorkspaceFactory(),
        cleared.workspace,
        factories.MigrationRunFactory(status=MigrationRun.Status.SUCCESS).workspace,
        factories.MigrationRunFactory(status=MigrationRun.Status.FAILURE).workspace,
    )
    # Workspaces the API shows without a run, the cleared ones included.
    assert workspaces_counts(user) == {
        "workspaces_found": 4,
        "workspaces_not_migrated": 2,
    }
