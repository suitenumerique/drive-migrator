"""ResanaDestinationBackend — wraps ResanaBackend and implements AbstractDestinationBackend."""

import csv
import os

from core.backends.destination import AbstractDestinationBackend
from core.destinations.resana.resana_backend import ResanaBackend


class ResanaDestinationBackend(AbstractDestinationBackend):
    """
    Destination backend that uploads the workspace to Resana via an async import job.

    The export is asynchronous: create_workspace() submits the job and returns
    immediately. The run stays PROCESSING; the refresh_resana_jobs management
    command sets it to SUCCESS once the job is over.
    """

    name = "resana"
    label = "Resana"

    def export(
        self,
        run,
        local_folder_path: str,
        source_ids: dict[str, str] | None = None,  # pylint: disable=unused-argument
    ) -> None:
        workspace = run.workspace
        if workspace.members:
            csv_path = os.path.join(local_folder_path, "osmose_users.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerows(
                    [m["name"], m["firstName"], m["email"]] for m in workspace.members
                )
        backend = ResanaBackend()
        backend.create_workspace(run)

    def get_error_details(self, run) -> list:
        backend = ResanaBackend()
        return backend.get_error_details(run)

    def retry(self, run) -> None:
        backend = ResanaBackend()
        backend.retry_job(run)

    def poll_completion(self, run) -> None:
        backend = ResanaBackend()
        backend.refresh_job(run)
