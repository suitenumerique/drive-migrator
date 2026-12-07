"""Tests for the Celery broker settings."""

from main.celery_app import app as celery_app


def test_visibility_timeout_outlasts_a_long_migration():
    """A reserved export must not come back to the queue during a migration.

    Redis requeues unacknowledged messages after the visibility timeout, and
    another worker then runs the same task a second time.
    """
    options = celery_app.conf.broker_transport_options

    assert options["visibility_timeout"] >= 24 * 60 * 60
