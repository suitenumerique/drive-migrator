"""Folder droits read from the Resana PHP portal (getFolders, getAllDossierDroit).

Pure helpers over getFolders items, plus the diagnostic log written when a
saveDroit on a root folder keeps failing on a child droit.
"""

import structlog

logger = structlog.get_logger(__name__)


def _folder_depth(folder: dict, by_id: dict) -> int:
    depth = 0
    seen = set()
    parent_id = folder.get("dossier_mere")
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        depth += 1
        parent = by_id.get(parent_id)
        if parent is None:
            break
        parent_id = parent.get("dossier_mere")
    return depth


def _folder_has_droit(folder: dict) -> bool:
    return _droit_ids(folder) is not None


def _droit_ids(folder: dict) -> list[str] | None:
    """User or group ids on a folder droit, or None when it has neither."""
    droit = folder.get("droit")
    if not isinstance(droit, dict):
        return None
    if (droit.get("type") or "") not in ("groupe", "utilisateur"):
        return None
    tab = droit.get("tabId")
    if tab is None:
        tab = droit.get("selected") or []
    if not isinstance(tab, list):
        tab = [tab]
    return [str(item) for item in tab]


def limited_to_someone_else(folder: dict, owners, user_id: str) -> bool:
    """True when live owners or the folder payload droit are not exactly us."""
    ours = [str(user_id)]
    if owners is not None and [str(item) for item in owners] != ours:
        return True
    tab = _droit_ids(folder)
    return tab is not None and tab != ours


def _is_descendant(folder: dict, ancestor_id: str, by_id: dict) -> bool:
    parent_id = folder.get("dossier_mere")
    seen = set()
    while parent_id and parent_id not in seen:
        if parent_id == ancestor_id:
            return True
        seen.add(parent_id)
        parent = by_id.get(parent_id)
        if parent is None:
            return False
        parent_id = parent.get("dossier_mere")
    return False


def descendants_with_droit(root_id: str, folders: list[dict]) -> list[dict]:
    """Descendants of `root_id` that have their own droit, shallowest first."""
    by_id = {folder["id"]: folder for folder in folders}
    descendants = [
        folder
        for folder in folders
        if folder["id"] != root_id
        and _folder_has_droit(folder)
        and _is_descendant(folder, root_id, by_id)
    ]
    descendants.sort(key=lambda folder: _folder_depth(folder, by_id))
    return descendants


def log_blocking_child_droits(
    lock_client, slug: str, root: dict, folders: list[dict], released: list[str]
) -> None:
    """Log every descendant droit when saveDroit still hits a child droit.

    We cleared every descendant droit getFolders showed, yet the portal still
    refuses. Read each listed descendant back so the log tells whether a droit
    went unseen (getAllDossierDroit shows one) or the blocking folder is not
    listed at all. Never raises: the caller re-raises the portal error.
    """
    by_id = {folder["id"]: folder for folder in folders}
    descendants = []
    for folder in folders:
        if folder["id"] == root["id"] or not _is_descendant(folder, root["id"], by_id):
            continue
        # Diagnostic only: any error must leave the caller's portal error to re-raise.
        try:
            live = lock_client.get_folder_droit(slug, folder["id"])
        except Exception as error:  # pylint: disable=broad-exception-caught  # noqa: BLE001
            live = f"error: {error}"
        descendants.append(
            {
                "id": folder["id"],
                "dossier_mere": folder.get("dossier_mere"),
                "listed_droit": folder.get("droit"),
                "live_droit": live,
            }
        )
    logger.warning(
        "resana_child_droit_still_blocking",
        slug=slug,
        root_id=root["id"],
        released_ids=released,
        descendants=descendants,
    )
