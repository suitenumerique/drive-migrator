"""HTTP client for the Resana PHP portal — reads the workspace members list.

Uses the same interstis_access token as the documented GED API, but talks to the
undocumented internal PHP endpoints (reverse-engineered from the portal's XHR calls).
Limited to what's needed to populate Workspace.members; does not read per-file permissions.
The user's role on a locked workspace is the one exception scraped from an HTML page.

The PHPSESSID and CSRF token both come from the resana-migrator bridge response
(see ResanaTokenManager), not from decoding the access token or scraping HTML.
"""

import html
import re
import threading

from celery.utils.log import get_task_logger

from core.retrying_session import RetryingSession

logger = get_task_logger(__name__)

_REQUEST_TIMEOUT = 30
# Portal lists are paged until a short page comes back. Interstis documents
# offset/limit on getPerimetre and gererPerimetresInformations.
_PAGE_SIZE = 50
GESTIONNAIRE_CODE = "GESTIONNAIRE"
# Role badge labels, as shown in the workspace page header.
ANIMATEUR_LABEL = "Animateur"
ROLE_LABELS = {ANIMATEUR_LABEL, "Contributeur", "Lecteur"}
# The redesigned header puts the role in a "Rôle dans l’espace" tooltip, the former
# one in a status paragraph. Both are still served, depending on the instance.
_ROLE_BADGE_RES = (
    re.compile(
        r'tooltip-title="R(?:ô|&ocirc;|&#244;)le dans l[^"]*?espace"[^>]*>'
        r"\s*<span[^>]*>\s*([^<]*?)\s*<"
    ),
    re.compile(r"ic-layout-header__user-status[^>]*>\s*([^<]*?)\s*<"),
)


class ResanaPortalError(Exception):
    """The portal answered HTTP 200 with an error object instead of the data."""


class ResanaMembersClient:
    """Reads the list of workspace members from the Resana PHP portal."""

    def __init__(
        self,
        *,
        access_token: str,
        session_id: str,
        csrf_token: str,
        base_url: str,
    ):
        self.base_url = base_url
        self._session = RetryingSession("RESANA", logger)
        self._session.cookies.set("interstis_access", access_token)
        self._session.cookies.set("PHPSESSID", session_id)
        self._session.headers["X-Requested-With"] = "XMLHttpRequest"
        self._session.headers["X-CSRF-TOKEN"] = csrf_token
        self._owner_thread = threading.get_ident()
        self._thread_sessions = threading.local()

    @property
    def session(self):
        """The HTTP session of the calling thread.

        requests.Session is not thread-safe, and fetch_members() calls this
        client from worker threads. Each other thread gets its own session,
        a copy of the cookies and headers of the one built here.
        """
        if threading.get_ident() == self._owner_thread:
            return self._session
        session = getattr(self._thread_sessions, "session", None)
        if session is None:
            session = RetryingSession("RESANA", logger)
            session.cookies.update(self._session.cookies)
            session.headers.update(self._session.headers)
            self._thread_sessions.session = session
        return session

    @session.setter
    def session(self, value):
        self._session = value

    def get_administered_organizations(self) -> list[dict]:
        """Return the organizations this session administers.

        Interstis includes Administrateur, Ambassadeur and Animateur
        d'organisation. The backend keeps only entries whose role field says
        Administrateur. Each item has a numeric id (as a string), a name and
        a type. There is no organization UUID.
        """
        return self._paginate(
            "/public/perimetre/getPerimetre",
            {"admin": "true", "licence": "true"},
            "tabPerimetres",
        )

    def get_organization_workspaces(self, organization_id: str) -> list[dict]:
        """Return every shared workspace of an organization.

        Includes workspaces the administrator is not a member of. Items carry
        the portal id and nom, not the GED UUID.
        """
        return self._paginate(
            "/public/admin/gererPerimetresInformations",
            {"id_perimetre_mere": organization_id, "json_uniquement": "true"},
            "tabPerimetreFilles",
        )

    def _paginate(self, path: str, base_data: dict, result_key: str) -> list[dict]:
        """POST `path` with offset/limit until a page is shorter than the limit."""
        offset = 0
        items: list[dict] = []
        seen: set[str] = set()
        while True:
            response = self.session.post(
                f"{self.base_url}{path}",
                data={**base_data, "offset": offset, "limit": _PAGE_SIZE},
                headers={"Accept": "application/json"},
                timeout=_REQUEST_TIMEOUT,
                retry=True,
            )
            payload = self._json_or_error(response)
            page = payload.get(result_key) or []
            fresh = []
            for item in page:
                key = str(item.get("id"))
                if key in seen:
                    continue
                seen.add(key)
                fresh.append(item)
            items.extend(fresh)
            # A repeated page means offset was ignored: stop rather than loop.
            if len(page) < _PAGE_SIZE or not fresh:
                break
            offset += _PAGE_SIZE
        return items

    @staticmethod
    def _json_or_error(response) -> dict:
        """Return the JSON body, or raise when the portal hid a refusal in it."""
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and data.get("error"):
            raise ResanaPortalError(str(data["error"]))
        if not isinstance(data, dict):
            raise ResanaPortalError("Portal response is not a JSON object")
        return data

    def get_workspaces(self) -> list[dict]:
        """Return all unlocked workspaces accessible to the current user as {slug, name, uuid} dicts."""
        resp = self.session.post(
            f"{self.base_url}/public/perimetre/getOngletTrie",
            timeout=_REQUEST_TIMEOUT,
            retry=True,
        )
        resp.raise_for_status()
        return self._parse_workspaces(resp.json())

    def get_locked_workspaces(self) -> list[dict]:
        """Return locked ("verrouille") workspaces as {slug, name, uuid} dicts.

        Locked workspaces are missing from getOngletTrie's response (see #169),
        so listerMesEspaces with archiveUnique=1 is the only way to resolve
        their slug.
        """
        resp = self.session.post(
            f"{self.base_url}/public/perimetre/listerMesEspaces",
            data={"archiveUnique": "1"},
            timeout=_REQUEST_TIMEOUT,
            retry=True,
        )
        resp.raise_for_status()
        return self._parse_workspaces(resp.json())

    def is_workspace_locked(self, slug: str) -> bool:
        """Return whether `slug` currently appears in the locked ("verrouille") workspaces list."""
        return any(ws["slug"] == slug for ws in self.get_locked_workspaces())

    @staticmethod
    def _parse_workspaces(data: dict) -> list[dict]:
        return [
            {
                "slug": perimetre["id"],
                "name": perimetre["nom"],
                "uuid": perimetre.get("uuid"),
            }
            for tab in data.get("tabData", [])
            for perimetre in tab.get("tabPerimetres", [])
        ]

    def find_slug_by_workspace_uuid(self, uuid: str) -> str | None:
        """Return the PHP slug of the workspace with this GED UUID, or None.

        Matches on the GED UUID rather than the name, since several workspaces
        can share a name. Checks unlocked workspaces first, then falls back to
        locked ones, which getOngletTrie omits entirely (#169).
        """
        for workspace in self.get_workspaces():
            if workspace["uuid"] == uuid:
                return workspace["slug"]
        for workspace in self.get_locked_workspaces():
            if workspace["uuid"] == uuid:
                return workspace["slug"]
        return None

    def get_own_role_label(self, slug: str) -> str | None:
        """Return the current user's role label in `slug` ("Animateur", ...), or None.

        Locked workspaces are missing from listerMesEspacesV2, so their role is read
        from the badge in the consulter page header. None means no badge was found,
        e.g. the portal redirected or served its login page (expired PHP session).
        """
        # A redirect may land on another page whose badge shows the role in the
        # session's current workspace, not in `slug`.
        resp = self.session.get(
            f"{self.base_url}/public/perimetre/consulter/{slug}",
            timeout=_REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        resp.raise_for_status()
        if resp.status_code != 200:
            return None
        for badge_re in _ROLE_BADGE_RES:
            match = badge_re.search(resp.text)
            if match is not None:
                return html.unescape(match.group(1)) or None
        return None

    def _fetch_raw_members(self, slug: str) -> list[dict]:
        """Return the raw listerUtilisateurByPerimetreAndGroupe payload.

        Requires the workspace to first be placed in session via
        GET .../perimetre/consulter/{slug} — a legacy constraint unrelated to
        CSRF, so this GET stays even without HTML scraping.
        """
        resp = self.session.get(
            f"{self.base_url}/public/perimetre/consulter/{slug}",
            timeout=_REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        resp = self.session.post(
            f"{self.base_url}/public/utilisateur/listerUtilisateurByPerimetreAndGroupe",
            data={"id_perimetre": slug, "chargerAllUtilisateurs": "1"},
            timeout=_REQUEST_TIMEOUT,
            retry=True,
        )
        resp.raise_for_status()
        return resp.json()

    def list_workspace_members(self, slug: str) -> list[dict]:
        """Return workspace members as {name, firstName, email} dicts."""
        return [
            {
                "name": entry.get("nom", ""),
                "firstName": entry.get("prenom", ""),
                "email": entry.get("mail_inscription", ""),
            }
            for entry in self._fetch_raw_members(slug)
        ]

    def get_workspaces_with_role(self) -> list[dict]:
        """Return all workspaces as {slug, name, role_code} dicts.

        listerMesEspacesV2 groups workspaces by role tab and resolves the
        current session's own role server-side (profilDroitCode), so no
        cross-referencing with a separate role catalog is needed.
        """
        resp = self.session.get(
            f"{self.base_url}/public/perimetre/listerMesEspacesV2",
            params={"sorting": "TRIE_GROUPE_UTILISATEUR"},
            timeout=_REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        return [
            {
                "slug": perimetre["id"],
                "name": perimetre["nom"],
                "role_code": perimetre["profilDroitCode"],
            }
            for tab in data.get("tabData", [])
            for perimetre in tab.get("tabPerimetres", [])
        ]
