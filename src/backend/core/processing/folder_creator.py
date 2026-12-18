import os
import shutil

from django.conf import settings

from celery.utils.log import get_task_logger

from core.backends.source import (
    AbstractSourceBackend,
    SourceFile,
    SourceFolder,
    SourceTokenExpired,
)
from core.models import Workspace
from core.utils import (
    ensure_file_uniqueness,
    ensure_inside_directory,
    get_dir_size,
    sanitize_path_component,
    sizeof_fmt,
    truncate_path_parts,
)

logger = get_task_logger(__name__)


class FolderCreator:  # pylint: disable=too-many-instance-attributes
    def __init__(self):
        self.files_count = None
        self.files_success = 0
        self.files_current = 0
        self.failed_files = []
        # Source file id -> path relative to the workspace root, for every file
        # actually written to disk.
        self.written_files = {}
        # Source folder id -> path relative to the workspace root, for every
        # folder created on disk.
        self.written_folders = {}
        # Source file ids whose download returned without error but left no file.
        self.not_written_ids = set()
        # Source file ids not downloaded: a resumed run already migrated them.
        self.migrated_ids = set()
        self._resumed_ids = frozenset()
        self.workspace = None

    def __get_files_count(self, folder: SourceFolder):
        count = len(folder.files)
        for child in folder.children:
            count += self.__get_files_count(child)
        return count

    def create_folder(
        self,
        workspace: Workspace,
        folder: SourceFolder,
        source_backend: AbstractSourceBackend,
        resumed_ids: frozenset = frozenset(),
    ) -> str:
        self.workspace = workspace
        self._resumed_ids = resumed_ids
        self.files_count = self.__get_files_count(folder)
        self.delete_folder(workspace)

        path = self.get_workspace_path(workspace)
        os.makedirs(path, exist_ok=True)

        for child in folder.children:
            self.__create_folder(path, workspace, child, source_backend)

        self.__download_folder_files(folder, path, source_backend)

        return path

    def get_workspace_path(self, workspace):
        return f"{settings.APP_WORK_DIR}/workspace_{workspace.id}"

    def delete_folder(self, workspace):
        path = self.get_workspace_path(workspace)
        if os.path.exists(path):
            shutil.rmtree(path)

    def __create_folder(
        self,
        current_dir: str,
        workspace: Workspace,
        folder: SourceFolder,
        source_backend: AbstractSourceBackend,
    ):
        path = truncate_path_parts(
            os.path.join(current_dir, sanitize_path_component(folder.name))
        )
        try:
            ensure_inside_directory(os.path.join(current_dir, folder.name), current_dir)
        except ValueError as error:
            logger.error("Refusing folder %s: %s", folder.name, error)
            self.__refuse_folder_files(folder, path, str(error))
            return
        if not os.path.exists(path):
            os.mkdir(path)
        if folder.id:
            self.written_folders[folder.id] = os.path.relpath(
                path, self.get_workspace_path(workspace)
            )

        for child in folder.children:
            self.__create_folder(path, workspace, child, source_backend)

        self.__download_folder_files(folder, path, source_backend)

    def __download_folder_files(
        self, folder: SourceFolder, path: str, source_backend: AbstractSourceBackend
    ):
        for file in folder.files:
            self.files_current += 1
            # shortcut: skipped by its source id alone. The source is unlocked
            # between the failure and the resumption (finalize_export), so a
            # file modified meanwhile keeps its old version on the destination:
            # compare its modification date or size if resumptions come late.
            if file.id in self._resumed_ids:
                self.migrated_ids.add(file.id)
                logger.info(
                    "Skipping file %s/%s, already migrated",
                    self.files_current,
                    self.files_count,
                )
                continue
            logger.info(
                "Downloading file %s/%s ...", self.files_current, self.files_count
            )

            destination = os.path.join(
                path, sanitize_path_component(file.name_with_extension)
            )
            try:
                ensure_inside_directory(
                    os.path.join(path, file.name_with_extension), path
                )
            except ValueError as error:
                logger.error("Refusing file %s: %s", file.name_with_extension, error)
                self.__add_failed_file(
                    file,
                    os.path.relpath(
                        destination, self.get_workspace_path(self.workspace)
                    ),
                    str(error),
                )
                continue

            destination_truncated = truncate_path_parts(destination)
            if destination != destination_truncated:
                logger.info(
                    "Truncated filename: %s into %s", destination, destination_truncated
                )
                destination = destination_truncated

            destination_uniqueness = ensure_file_uniqueness(destination)
            if destination != destination_uniqueness:
                logger.info(
                    "Uniquenessify filename: %s into %s",
                    destination,
                    destination_uniqueness,
                )
                destination = destination_uniqueness

            relative_path = os.path.relpath(
                destination, self.get_workspace_path(self.workspace)
            )
            try:
                source_backend.download_file(file, destination)
            except SourceTokenExpired as error:
                # Every remaining file would fail the same way: stop the run,
                # so the user is asked to log in again.
                self.__add_failed_file(file, relative_path, str(error))
                raise
            # Broad on purpose: source_backend is backend-agnostic (Resana, Osmose,
            # filesystem...), so we can't target a specific exception type here. One
            # file failing must not abort the rest of the workspace's download.
            except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                logger.error(
                    "Failed to download %s: %s", file.name_with_extension, error
                )
                if os.path.exists(destination):
                    os.remove(destination)
                self.__add_failed_file(file, relative_path, str(error))
                continue

            if not os.path.isfile(destination):
                logger.error(
                    "Download of %s reported success but wrote no file",
                    file.name_with_extension,
                )
                self.not_written_ids.add(file.id)
                self.__add_failed_file(
                    file, relative_path, "Download reported success but wrote no file"
                )
                continue

            self.written_files[file.id] = relative_path

            size = get_dir_size(self.get_workspace_path(self.workspace))
            size_formatted = sizeof_fmt(size)
            logger.info("Directory size: %s (%s)", size_formatted, size)
            self.files_success += 1

    def __refuse_folder_files(self, folder: SourceFolder, path: str, error: str):
        """Report every file of a refused folder, and of its sub-folders, as
        failed."""
        for file in folder.files:
            self.files_current += 1
            self.__add_failed_file(
                file,
                os.path.relpath(
                    os.path.join(
                        path, sanitize_path_component(file.name_with_extension)
                    ),
                    self.get_workspace_path(self.workspace),
                ),
                error,
            )
        for child in folder.children:
            self.__refuse_folder_files(
                child,
                os.path.join(path, sanitize_path_component(child.name)),
                error,
            )

    def __add_failed_file(self, file: SourceFile, relative_path: str, error: str):
        self.failed_files.append(
            {
                "id": file.id,
                "name": file.name_with_extension,
                "path": relative_path,
                "error": error,
            }
        )
