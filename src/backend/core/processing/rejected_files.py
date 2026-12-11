"""Archive of the files a destination refused, for the user to fetch them back."""

import os
import zipfile

from django.conf import settings

from celery.utils.log import get_task_logger

from core.backends.destination import (
    MEMBERS_CSV_FILENAME,
    AbstractDestinationBackend,
    RejectedFile,
)
from core.backends.source import SourceManager
from core.models import MigrationRun
from core.processing.folder_helper import ArchiveManager

logger = get_task_logger(__name__)

# pylint: disable-next=fixme
# TODO: French only until the backend ships translations (.po).
REJECTED_FILES_CSV_NAME = "fichiers-non-migres.csv"
REJECTED_FILES_S3_KEY = "rejected_files_s3_key"


class RejectedFilesArchive:
    """Record the files a destination refused and push a zip of them to S3.

    To call from the destination export() before its end-of-migration mail, while
    the local folder still holds the files, so the mail can link the zip.
    """

    def __init__(self, run: MigrationRun, destination: AbstractDestinationBackend):
        self.run = run
        self.destination = destination

    @property
    def s3_key(self) -> str:
        return f"workspace_{self.run.workspace_id}_rejected_{self.destination.name}.zip"

    @staticmethod
    def clear_previous_runs(run: MigrationRun) -> None:
        """Delete the zips of the earlier runs of run's workspace, and the zip
        of an earlier attempt of run, so nothing links them any more.

        A zip S3 failed to delete is only unlinked: the next run of its
        destination overwrites it.
        """
        earlier_runs = MigrationRun.objects.filter(
            workspace_id=run.workspace_id,
            destination_metadata__has_key=REJECTED_FILES_S3_KEY,
        ).exclude(id=run.id)
        # run itself is changed on the instance the export goes on saving.
        for cleared in [*earlier_runs, run]:
            s3_key = cleared.destination_metadata.pop(REJECTED_FILES_S3_KEY, None)
            if s3_key is None:
                continue
            try:
                ArchiveManager().delete_file(s3_key)
            # Broad on purpose: S3 being unreachable must not block a new run.
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception("Could not delete the rejected files zip %s", s3_key)
            cleared.save(update_fields=["destination_metadata", "updated_at"])

    def build(self, local_folder_path: str, rejected: list[RejectedFile]) -> None:
        # The members listing is the migrator's file, not one of the user's.
        rejected = [
            rejected_file
            for rejected_file in rejected
            if rejected_file.path != MEMBERS_CSV_FILENAME
        ]
        self._record(rejected)
        self.run.destination_metadata.pop(REJECTED_FILES_S3_KEY, None)
        if rejected and self._upload_zip(local_folder_path, rejected):
            self.run.destination_metadata[REJECTED_FILES_S3_KEY] = self.s3_key
        self.run.save(
            update_fields=["upload_errors", "destination_metadata", "updated_at"]
        )

    @staticmethod
    def get_download_url(run: MigrationRun | None) -> str | None:
        """Short-lived URL of the zip of run, None when it refused nothing."""
        s3_key = run.destination_metadata.get(REJECTED_FILES_S3_KEY) if run else None
        if not s3_key:
            return None
        return ArchiveManager().get_presigned_url(s3_key)

    def _record(self, rejected: list[RejectedFile]) -> None:
        """Replace the upload errors of the run."""
        self.run.upload_errors = [
            {
                "destination": self.destination.name,
                "path": rejected_file.path,
                "error": rejected_file.code,
                **({"item_id": rejected_file.item_id} if rejected_file.item_id else {}),
            }
            for rejected_file in rejected
        ]

    def _upload_zip(self, local_folder_path: str, rejected: list[RejectedFile]) -> bool:
        """Return whether the zip reached S3: the files are on the destination
        already, so failing to archive the refused ones must not fail the run."""
        zip_path = os.path.join(settings.APP_WORK_DIR, self.s3_key)
        try:
            os.makedirs(settings.APP_WORK_DIR, exist_ok=True)
            # Stored, not deflated: refused files are often big and already
            # compressed (pdf, docx, media), compressing them again only costs time.
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zip_file:
                for rejected_file in rejected:
                    local_path = os.path.join(local_folder_path, rejected_file.path)
                    if os.path.isfile(local_path):
                        zip_file.write(local_path, rejected_file.path)
                    else:
                        logger.warning(
                            "Refused file missing locally, left out of the zip"
                        )
                csv_content = self.run.get_failed_files_csv(
                    SourceManager().get_backend().label
                )
                zip_file.writestr(REJECTED_FILES_CSV_NAME, csv_content)
            ArchiveManager().upload_file(zip_path, self.s3_key)
        # Broad on purpose: whatever prevents building or storing the zip (S3
        # outage, full disk...), the mail still goes out with the CSV.
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(
                "Could not archive the files refused by %s for workspace %s",
                self.destination.name,
                self.run.workspace_id,
            )
            return False
        finally:
            if os.path.exists(zip_path):
                os.remove(zip_path)
        return True
