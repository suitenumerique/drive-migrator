"""HTTP client for the Resana PHP portal: locks a workspace and its folders during migration.

Uses the same interstis_access token as the documented GED API, but talks to the
undocumented internal PHP endpoints (reverse-engineered from the portal's XHR calls).
Limited to what's needed to lock a workspace for the duration of a migration (#215):
freeze it against edits, list folders (and clear blocking droits when needed),
grant the migration account access to every folder, and download files the GED
API hides behind a file-level droit.
"""

import html
import json
import os
import re

import structlog
from celery.utils.log import get_task_logger

from core.retrying_session import RetryingSession

logger = get_task_logger(__name__)
struct_logger = structlog.get_logger(__name__)

_REQUEST_TIMEOUT = 30
# Listing a large folder can take Resana more than 30s to answer.
_LISTING_TIMEOUT = 60
_DOWNLOAD_TIMEOUT = 60
_CHUNK_SIZE = 8192


class ResanaLockError(Exception):
    """Raised when a PHP portal call answered but did not have the expected effect."""


class ResanaChildDroitError(ResanaLockError):
    """saveDroit refused because a descendant folder still has its own droit.

    The portal answers HTTP 200 with this error and applies nothing.
    """


class ResanaParentDroitError(ResanaLockError):
    """deverouilleDossier refused because an ancestor folder is still locked.

    The portal answers HTTP 200 with this error and applies nothing.
    """


# The portal answers HTTP 200 with this body (success is absent), applying nothing:
# {"error": {"message": "Un droit est déjà appliqué sur l'un des dossiers enfants !",
#            "titre": ""}}
# We match on the stable substring: the apostrophe in "l'un" is a straight quote.
_CHILD_DROIT_MESSAGE = "dossiers enfants"
# "Un dossier parent vérouillé bloque cette action."
_PARENT_LOCKED_MESSAGE = "dossier parent"


_LI_INFORMATION_ID = re.compile(r"""id=["']li_information_(\d+)""")
_SPAN_TITRE = re.compile(r"""id=["']span_titre_(\d+)["'][^>]*>([^<]*)""", re.I)
_LOUPE_VALUE = re.compile(
    r"""actualite_loupe_viewer["'][^>]*value=["'](\d+)_(.+?)["']""",
    re.I,
)
_FILE_LIST_KEYS = ("tabInformation", "informations", "files")


def _lists_of_files(container: dict) -> list:
    raws = []
    for key in _FILE_LIST_KEYS:
        value = container.get(key)
        if isinstance(value, list):
            raws.extend(value)
    return raws


def _is_file_entry(raw) -> bool:
    """getPerimeterElements lists the subfolders next to the files at offset 0."""
    return isinstance(raw, dict) and raw.get("type") in (None, "file")


def _information_item(raw: dict) -> dict | None:
    file_id = raw.get("id")
    if file_id is None:
        file_id = raw.get("id_information")
    if file_id is None:
        return None
    item = {
        "id": str(file_id),
        "name": raw.get("name") or raw.get("titre") or "",
    }
    extension = raw.get("extension")
    if extension:
        extension = str(extension)
        item["extension"] = extension if extension.startswith(".") else f".{extension}"
    if "droit" in raw:
        item["droit"] = raw["droit"]
    if "verrouillage" in raw:
        item["verrouillage"] = raw["verrouillage"]
    return item


def _collect_informations(payload: dict) -> list[dict]:
    """Flatten files out of a PHP GED listing JSON body."""
    raws = _lists_of_files(payload)
    for folder in payload.get("folders") or payload.get("tabDossier") or []:
        if isinstance(folder, dict):
            raws.extend(_lists_of_files(folder))
    listed = []
    seen = set()
    for raw in raws:
        if not isinstance(raw, dict):
            continue
        item = _information_item(raw)
        if item is None or item["id"] in seen:
            continue
        seen.add(item["id"])
        listed.append(item)
    return listed


def _loupe_extension(suffix: str) -> str:
    """Turn the loupe `value` suffix (`_.pdf` or `name.pdf`) into an extension."""
    suffix = html.unescape(suffix)
    if suffix.startswith("."):
        return suffix
    _, extension = os.path.splitext(suffix)
    return extension


def _informations_from_html(markup: str) -> list[dict]:
    """Pull information ids, titles and extensions out of the PHP GED HTML listing."""
    titles = {
        file_id: html.unescape(title).strip()
        for file_id, title in _SPAN_TITRE.findall(markup)
    }
    extensions = {}
    for file_id, suffix in _LOUPE_VALUE.findall(markup):
        extension = _loupe_extension(suffix)
        if extension:
            extensions[file_id] = extension
    listed = []
    seen = set()
    for file_id in _LI_INFORMATION_ID.findall(markup):
        if file_id in seen:
            continue
        seen.add(file_id)
        item = {"id": file_id, "name": titles.get(file_id, "")}
        if file_id in extensions:
            item["extension"] = extensions[file_id]
        listed.append(item)
    return listed


def _raise_unless_success(resp) -> None:
    """Raise unless the response is the portal's JSON `{"success": true}`.

    An expired session answers with the login page instead, which a bare
    raise_for_status() would let through as a success. A child-folder droit
    conflict is its own error: the call did not apply.
    """
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as exc:
        raise ResanaLockError(f"Non-JSON response from {resp.url}") from exc
    if isinstance(data, dict) and data.get("success") is True:
        return
    message = ""
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        message = str(error.get("message") or "")
    if _CHILD_DROIT_MESSAGE in message:
        raise ResanaChildDroitError(message)
    if _PARENT_LOCKED_MESSAGE in message:
        raise ResanaParentDroitError(message)
    raise ResanaLockError(f"Unsuccessful response from {resp.url}: {data!r}")


def _has_json_error(body: bytes) -> bool:
    """True when a JSON object carries an `error` key, including a partial chunk."""
    stripped = body.lstrip()
    if stripped.startswith(b'{"error"') or stripped.startswith(b'{ "error"'):
        return True
    try:
        data = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(data, dict) and "error" in data


def _is_portal_download_error(first: bytes, headers) -> bool:
    """True when downloadFichier returned a login page or a JSON error body.

    An attached HTML or JSON file is the document itself and is kept.
    """
    disposition = headers.get("Content-Disposition") or ""
    if "attachment" in disposition.lower():
        return False
    content_type = (headers.get("Content-Type") or "").split(";", 1)[0]
    content_type = content_type.strip().lower()
    stripped = first.lstrip()
    lowered = stripped.lower()
    if content_type == "application/json" or stripped.startswith(b"{"):
        return _has_json_error(stripped)
    return lowered.startswith(b"<!doctype") or lowered.startswith(b"<html")


class ResanaLockClient:
    """Locks/unlocks a workspace and grants/releases folder access during migration."""

    def __init__(
        self,
        *,
        access_token: str,
        session_id: str,
        csrf_token: str,
        base_url: str,
    ):
        self.base_url = base_url
        # Every call is retried, POSTs included: the reads have no side effect, and
        # figer/defiger/saveDroit/deverouilleDossier set a state, so replaying one
        # that already went through leaves the workspace as intended. Observed on
        # Resana: a second saveDroit keeps the rights saved by the first one, which
        # deverouilleDossier restores.
        self.session = RetryingSession("RESANA", logger)
        self.session.cookies.set("interstis_access", access_token)
        self.session.cookies.set("PHPSESSID", session_id)
        self.session.headers["X-Requested-With"] = "XMLHttpRequest"
        self.session.headers["X-CSRF-TOKEN"] = csrf_token

    def get_connected_user_id(self) -> str:
        """Return the PHP user id of the account this session is logged in as."""
        resp = self.session.get(
            f"{self.base_url}/public/aide/getEnvironmentVariables",
            headers={"Accept": "application/json"},
            timeout=_REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return str(resp.json()["utilisateurConnecte"]["id"])

    def list_folders(self, slug: str) -> list[dict]:
        """Return every folder from getFolders, including ones nested in children.

        Each item has id, name, dossier_mere, and droit/defaut when the payload has them.
        A child that omits dossier_mere is recorded under the parent it was nested in.
        """
        resp = self.session.post(
            f"{self.base_url}/public/dossier/getFolders",
            params={"slug": slug},
            data={"allFolders": "true", "perimeterId": slug},
            timeout=_REQUEST_TIMEOUT,
            retry=True,
        )
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ResanaLockError(f"Non-JSON response from {resp.url}") from exc
        if not isinstance(payload, dict) or payload.get("error"):
            raise ResanaLockError(f"Unsuccessful response from {resp.url}: {payload!r}")
        folders = payload.get("folders")
        if not isinstance(folders, list):
            raise ResanaLockError(f"Unsuccessful response from {resp.url}: {payload!r}")
        listed = []
        seen = set()

        def visit(raw: dict, parent_id: str | None) -> None:
            folder_id = raw["id"]
            if folder_id in seen:
                return
            seen.add(folder_id)
            dossier_mere = raw.get("dossier_mere")
            if dossier_mere is None:
                dossier_mere = parent_id
            folder = {
                "id": folder_id,
                "name": raw.get("name", ""),
                "dossier_mere": dossier_mere,
            }
            if "droit" in raw:
                folder["droit"] = raw["droit"]
            if "defaut" in raw:
                folder["defaut"] = raw["defaut"]
            listed.append(folder)
            for child in raw.get("children") or []:
                visit(child, folder_id)

        for raw in folders:
            visit(raw, None)
        return listed

    def get_top_level_folder_ids(self, slug: str) -> list[str]:
        """Return the ids of root folders only (dossier_mere is None).

        saveDroit/deverouilleDossier cascade to sub-folders. A file that
        already has its own droit is left untouched and is downloaded via
        the PHP portal instead.
        """
        return [
            folder["id"]
            for folder in self.list_folders(slug)
            if folder.get("dossier_mere") is None
        ]

    def get_folder_access_owners(self, slug: str, folder_id: str) -> list[str] | None:
        """Return the user ids a folder is restricted to, or None if unrestricted
        (or restricted some other way, e.g. a group, out of scope for our own check).
        """
        data = self.get_folder_droit(slug, folder_id)
        if data.get("type") != "utilisateur":
            return None
        return data.get("selected", [])

    def get_folder_droit(self, slug: str, folder_id: str) -> dict:
        """Return the raw getAllDossierDroit payload. `type` is null when unrestricted."""
        resp = self.session.post(
            f"{self.base_url}/public/dossier/getAllDossierDroit",
            params={"slug": slug},
            files={
                "dossierId": (None, folder_id),
                "id_socket": (None, "undefined"),
            },
            timeout=_REQUEST_TIMEOUT,
            retry=True,
        )
        resp.raise_for_status()
        return resp.json()

    def lock_workspace(self, slug: str) -> None:
        """Freeze the workspace (figer): archives it, blocking new content for everyone.

        figer answers with a bare 302 whether it worked or the session expired,
        so callers must check the resulting state themselves.
        """
        resp = self.session.post(
            f"{self.base_url}/public/perimetre/figer",
            params={"slug": slug, "socket": "undefined", "peri": slug},
            timeout=_REQUEST_TIMEOUT,
            allow_redirects=False,
            retry=True,
        )
        resp.raise_for_status()

    def unlock_workspace(self, slug: str) -> None:
        """Reverse lock_workspace (defiger). Same unverifiable 302 as figer."""
        resp = self.session.post(
            f"{self.base_url}/public/perimetre/defiger",
            params={"slug": slug, "socket": "undefined", "peri": slug},
            timeout=_REQUEST_TIMEOUT,
            allow_redirects=False,
            retry=True,
        )
        resp.raise_for_status()

    def grant_folder_access(self, slug: str, folder_id: str, user_id) -> None:
        """Restrict a folder to a nominative list containing only `user_id`.

        This overwrites whatever access was previously configured on the folder
        (and cascades to sub-folders). A file that already has its own droit
        keeps it; those are downloaded via download_file(). The restriction is
        left in place after the migration.
        """
        resp = self.session.post(
            f"{self.base_url}/public/dossier/saveDroit",
            params={"slug": slug},
            files={
                "type": (None, "utilisateur"),
                "tabId[]": (None, str(user_id)),
                "dossierId": (None, folder_id),
                "id_socket": (None, "undefined"),
            },
            timeout=_REQUEST_TIMEOUT,
            retry=True,
        )
        _raise_unless_success(resp)

    def list_files(self, slug: str, folder_id: str) -> list[dict]:
        """Return the files (informations) in `folder_id`.

        getPerimeterElements answers `tabInformation` and reads only
        `perimetreId`, `dossierId` and `offset`: under other names it returns
        `[]` even when the folder has files.
        The portal answers 20 files per call and reads `offset` as a number of
        files, so the offset moves by the files of `tabInformation` received,
        readable or not, until a page sends none. A page already returned
        means the portal ignored the offset. If the first page is empty, fall back to the PHP GED listing
        (listeActualitesPerimetre), which animators use to see locked files.
        """
        folder_id = str(folder_id)
        listed = []
        seen = set()
        offset = 0
        previous_files = None
        while True:
            payload = self._post_file_listing(
                f"{self.base_url}/public/information/getPerimeterElements",
                slug,
                {"perimetreId": slug, "dossierId": folder_id, "offset": str(offset)},
            )
            if payload.get("error"):
                raise ResanaLockError(
                    f"Unsuccessful response from getPerimeterElements: {payload!r}"
                )
            tab = payload.get("tabInformation")
            files = (
                [raw for raw in tab if _is_file_entry(raw)]
                if isinstance(tab, list)
                else []
            )
            page = _collect_informations({**payload, "tabInformation": files})
            page_ids = [item["id"] for item in page]
            if (page_ids and set(page_ids) <= seen) or (
                files and files == previous_files
            ):
                raise ResanaLockError(
                    f"getPerimeterElements repeated a page at offset {offset}"
                )
            previous_files = files
            if not page and not files:
                if offset == 0:
                    return self._list_files_from_actualites(slug, folder_id)
                return listed
            for item in page:
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                listed.append(item)
            # The portal counts every file it sent, readable or not.
            offset += len(files) or len(page)

    def _list_files_from_actualites(self, slug: str, folder_id: str) -> list[dict]:
        """List files the way the PHP GED folder view does."""
        resp = self.session.post(
            f"{self.base_url}/public/information/listeActualitesPerimetre",
            params={"slug": slug},
            data={
                "offcetDebut": "0",
                "uniqueJSON": "true",
                "idDossier": folder_id,
                "dossier_mode": "true",
                "noLimitNombre": "1",
            },
            timeout=_LISTING_TIMEOUT,
            retry=True,
        )
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError:
            return _informations_from_html(resp.text)
        if isinstance(payload, dict):
            if payload.get("error"):
                raise ResanaLockError(
                    f"Unsuccessful response from {resp.url}: {payload!r}"
                )
            items = _collect_informations(payload)
            return items or _informations_from_html(resp.text)
        if isinstance(payload, list):
            return _collect_informations({"tabInformation": payload})
        return _informations_from_html(resp.text)

    def _post_file_listing(self, url: str, slug: str, data: dict) -> dict:
        resp = self.session.post(
            url,
            params={"slug": slug},
            data=data,
            timeout=_LISTING_TIMEOUT,
            retry=True,
        )
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ResanaLockError(f"Non-JSON response from {resp.url}") from exc
        if not isinstance(payload, dict):
            raise ResanaLockError(f"Unsuccessful response from {resp.url}: {payload!r}")
        return payload

    def download_file(
        self, slug: str, information_id: str, destination_path: str
    ) -> None:
        """Download a file the PHP GED can see even when GED explore hides it."""
        url = f"{self.base_url}/public/document/downloadFichier/{information_id}"
        with self.session.get(
            url,
            params={"slug": slug},
            stream=True,
            timeout=_DOWNLOAD_TIMEOUT,
            retry=True,
        ) as resp:
            resp.raise_for_status()
            iterator = resp.iter_content(chunk_size=_CHUNK_SIZE)
            first = next(iterator, b"")
            if _is_portal_download_error(first, resp.headers):
                raise ResanaLockError(
                    f"Unsuccessful response from {resp.url}: not a file"
                )
            with open(destination_path, "wb") as handle:
                if first:
                    handle.write(first)
                for chunk in iterator:
                    handle.write(chunk)

    def release_folder_access(self, slug: str, folder_id: str) -> None:
        """Clear the folder's current droit via deverouilleDossier.

        Used at the start of a migration to remove a pre-existing restriction
        that would hide files from the migration account. A `success` answer
        is not trusted on its own: the droit is read back and must be gone.
        """
        resp = self.session.post(
            f"{self.base_url}/public/dossier/deverouilleDossier",
            params={"slug": slug},
            files={
                "folderId": (None, folder_id),
                "id_socket": (None, "undefined"),
            },
            timeout=_REQUEST_TIMEOUT,
            retry=True,
        )
        _raise_unless_success(resp)
        droit = self.get_folder_droit(slug, folder_id)
        if droit.get("type"):
            struct_logger.warning(
                "resana_folder_droit_still_present_after_release",
                slug=slug,
                folder_id=folder_id,
                droit=droit,
            )
            raise ResanaLockError(
                f"Folder {folder_id} still has a droit after deverouilleDossier: "
                f"{droit!r}"
            )
