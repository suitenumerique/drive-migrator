"""ArchiveDestinationBackend — wraps ArchiveManager and implements AbstractDestinationBackend."""

import csv
import os

from django.conf import settings
from django.utils.translation import gettext_lazy as _

from core.backends.destination import (
    MEMBERS_CSV_FILENAME,
    AbstractDestinationBackend,
)
from core.mails_manager import MailsManager
from core.models import MigrationRun
from core.processing.folder_helper import ARCHIVE_S3_KEY, ArchiveManager


class ArchiveDestinationBackend(AbstractDestinationBackend):
    """
    Destination backend that zips the local workspace folder and uploads it to S3.

    Wraps ArchiveManager (existing logic) and exposes the AbstractDestinationBackend
    interface. The archive includes any files placed in the local folder by the source
    backend's prepare_export() hook (e.g. a members CSV for Osmose).
    """

    name = "archive"
    label = "Archive ZIP"

    def export(
        self,
        run,
        local_folder_path: str,
        source_ids: dict[str, str] | None = None,  # pylint: disable=unused-argument
    ) -> None:
        workspace = run.workspace
        csv_path = None
        if workspace.members:
            csv_path = os.path.join(local_folder_path, MEMBERS_CSV_FILENAME)
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerows(
                    [m["name"], m["firstName"], m["email"]] for m in workspace.members
                )
        manager = ArchiveManager()
        manager.zip_workspace_folder(workspace)
        if csv_path:
            os.remove(csv_path)
        run.destination_metadata[ARCHIVE_S3_KEY] = manager.upload_archive(workspace)
        run.save(update_fields=["destination_metadata", "updated_at"])
        title = _(f"Votre archive de l'espace {workspace.title} est prête !")
        download_url = f"{settings.LOGIN_REDIRECT_URL}/download-archive/?workspaceId={workspace.id}"
        MailsManager().send_migration_mail(
            run.user,
            run,
            "archive_download",
            {"title": title, "download_url": download_url},
        )
        run.finish(MigrationRun.Status.SUCCESS)

    def get_download_url(self, run) -> str:
        manager = ArchiveManager()
        return manager.get_download_url(run)
