"""Command to set all workspaces status to NONE"""
from django.core.management.base import BaseCommand

from core.models import MigrationRun


class Command(BaseCommand):
    """Command to set all workspaces status to NONE"""

    help = "Set all workspaces status to NONE"

    def handle(self, *args, **options):
        # Cleared runs are hidden from their workspace and kept as history.
        MigrationRun.objects.exclude(status=MigrationRun.Status.CLEARED).update(
            status=MigrationRun.Status.CLEARED
        )
