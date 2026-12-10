"""Command to set all workspaces status to NONE"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from core.models import MigrationRun


class Command(BaseCommand):
    """Command to set all workspaces status to NONE"""

    help = "Set all workspaces status to NONE"

    def handle(self, *args, **options):
        runs = MigrationRun.objects.exclude(status=MigrationRun.Status.CLEARED)
        # A run in progress is cleared too: its export keeps running, and
        # MigrationRun.finish() then leaves it cleared.
        in_progress = runs.in_progress().count()
        # Cleared runs are hidden from their workspace and kept as history.
        cleared = runs.update(
            status=MigrationRun.Status.CLEARED, updated_at=timezone.now()
        )
        self.stdout.write(f"{cleared} run(s) cleared, {in_progress} in progress")
