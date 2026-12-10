"""Command to refresh the Resana runs via polling their job status"""
from django.core.management.base import BaseCommand

from core.destinations.resana.resana_backend import ResanaBackend
from core.models import MigrationRun


class Command(BaseCommand):
    """Command to refresh the Resana runs via polling their job status"""

    help = "Refresh workspaces resana status via pooling jobs status"

    def handle(self, *args, **options):
        # Runs still in the export task have no job yet.
        runs = MigrationRun.objects.select_related("workspace", "user").filter(
            destination="resana",
            status=MigrationRun.Status.PROCESSING,
            destination_metadata__has_key="job_id",
        )
        self.stdout.write(f"Workspaces to process {len(runs)}")
        resana_backend = ResanaBackend()
        for run in runs:
            self.stdout.write(
                f"Processing {run.workspace_id} {run.workspace.title} ..."
            )
            resana_backend.refresh_job(run)
