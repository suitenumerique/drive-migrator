"""Command to keep alive the Resana sessions of queued or running migrations."""

from typing import Any

from django.core.management.base import BaseCommand

from core.sources.resana.keepalive import keep_resana_sessions_alive


class Command(BaseCommand):
    """Refresh the Resana offline tokens before Keycloak ends them for inactivity."""

    help = (
        "Refresh the Resana offline tokens of users with a migration queued or "
        "running, before their idle timeout. Run every 15 minutes."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        keep_resana_sessions_alive()
