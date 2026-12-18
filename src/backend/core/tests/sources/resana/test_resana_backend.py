"""Tests for ResanaSourceBackend."""

# pylint: disable=protected-access
from unittest.mock import MagicMock, patch

import pytest
import requests

from core.backends.source import (
    AbstractSourceBackend,
    SourceFile,
    SourceFolder,
    SourceWorkspace,
)
from core.sources.resana.backend import ResanaSourceBackend
from core.sources.resana.token_manager import ResanaTokenExpired

pytestmark = pytest.mark.django_db


def _make_workspace(user=None):
    ws = MagicMock()
    ws.source_id = "ws-uuid"
    ws.migration_user = user or MagicMock()
    ws.source_lock_state = {}
    return ws


# ---------------------------------------------------------------------------
# Class contract
# ---------------------------------------------------------------------------


def test_implements_abstract_source_backend():
    """ResanaSourceBackend satisfies the AbstractSourceBackend interface."""
    assert issubclass(ResanaSourceBackend, AbstractSourceBackend)


def test_source_type_is_resana():
    """source_type class attribute is set to 'resana'."""
    assert ResanaSourceBackend.source_type == "resana"


# ---------------------------------------------------------------------------
# _get_client() — token resolution
# ---------------------------------------------------------------------------


def test_get_client_uses_token_manager(settings):
    """_get_client() resolves a token via ResanaTokenManager and passes it to InterstisClient."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    user = MagicMock()
    backend = ResanaSourceBackend()
    backend._user = user

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            backend._get_client()

    mock_tm.assert_called_once_with(user)
    mock_client.assert_called_once_with("tok")


def test_get_client_raises_when_no_user_set(settings):
    """_get_client() raises RuntimeError if no user has been set on the backend."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    backend = ResanaSourceBackend()

    with pytest.raises(RuntimeError, match="No user context"):
        backend._get_client()


def test_get_client_propagates_token_expired(settings):
    """_get_client() lets ResanaTokenExpired bubble up when the token is invalid."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    user = MagicMock()
    backend = ResanaSourceBackend()
    backend._user = user

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.side_effect = ResanaTokenExpired("expired")

        with pytest.raises(ResanaTokenExpired):
            backend._get_client()


# ---------------------------------------------------------------------------
# get_workspaces()
# ---------------------------------------------------------------------------


def _patch_get_workspaces_clients(
    mock_client,
    mock_members_client,
    *,
    raw_workspaces,
    workspaces_with_role=None,
    portal_workspaces=None,
):
    mock_client.return_value.get_workspaces.return_value = raw_workspaces
    mock_members_client.return_value.get_workspaces_with_role.return_value = (
        workspaces_with_role or []
    )
    mock_members_client.return_value.get_workspaces.return_value = (
        portal_workspaces or []
    )
    mock_members_client.return_value.get_locked_workspaces.return_value = []


def test_get_workspaces_converts_raw_dicts_to_source_workspaces(settings):
    """get_workspaces() converts each raw workspace dict into a SourceWorkspace."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    raw_workspaces = [
        {"uuid": "ws-1", "name": "Espace Projet", "isPersonalWorkspace": False},
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client,
                    mock_members,
                    raw_workspaces=raw_workspaces,
                    workspaces_with_role=[
                        {
                            "slug": "slug-1",
                            "name": "Espace Projet",
                            "role_code": "GESTIONNAIRE",
                        }
                    ],
                    portal_workspaces=[
                        {"slug": "slug-1", "name": "Espace Projet", "uuid": "ws-1"}
                    ],
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert len(result) == 1
    assert isinstance(result[0], SourceWorkspace)
    assert result[0].id == "ws-1"
    assert result[0].title == "Espace Projet"


def test_get_workspaces_unescapes_html_entities_in_title(settings):
    """Resana returns names HTML-escaped (e.g. &#039; for apostrophe); decode them."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    raw_workspaces = [
        {
            "uuid": "ws-1",
            "name": "Rapports d&#039;activit&eacute; &amp; suivi",
            "isPersonalWorkspace": False,
        }
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client,
                    mock_members,
                    raw_workspaces=raw_workspaces,
                    workspaces_with_role=[
                        {
                            "slug": "slug-1",
                            "name": "Rapports d'activité & suivi",
                            "role_code": "GESTIONNAIRE",
                        }
                    ],
                    portal_workspaces=[
                        {
                            "slug": "slug-1",
                            "name": "Rapports d'activité & suivi",
                            "uuid": "ws-1",
                        }
                    ],
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert result[0].title == "Rapports d'activité & suivi"


def test_get_workspaces_stores_user_on_backend(settings):
    """get_workspaces() stores the user on the backend so _get_client() can use it later."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    user = MagicMock()
    backend = ResanaSourceBackend()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client, mock_members, raw_workspaces=[]
                )
                backend.get_workspaces(user)

    assert backend._user is user


# ---------------------------------------------------------------------------
# get_workspaces() — role-based filtering
# ---------------------------------------------------------------------------


def test_get_workspaces_excludes_workspace_when_user_is_not_manager(settings):
    """A workspace where the user is only Lecteur/Contributeur (not GESTIONNAIRE) is excluded."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    raw_workspaces = [
        {"uuid": "ws-1", "name": "groupe2", "isPersonalWorkspace": False},
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client,
                    mock_members,
                    raw_workspaces=raw_workspaces,
                    workspaces_with_role=[
                        {"slug": "2137456", "name": "groupe2", "role_code": "VISITEUR"}
                    ],
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert not result


def test_get_workspaces_excludes_workspace_when_user_is_only_contributeur(settings):
    """A workspace where the user is Contributeur (not GESTIONNAIRE) is excluded."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    raw_workspaces = [
        {"uuid": "ws-1", "name": "groupe1", "isPersonalWorkspace": False},
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client,
                    mock_members,
                    raw_workspaces=raw_workspaces,
                    workspaces_with_role=[
                        {
                            "slug": "2137455",
                            "name": "groupe1",
                            "role_code": "CONTRIBUTEUR",
                        }
                    ],
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert not result


def test_get_workspaces_includes_workspace_when_user_is_manager(settings):
    """A workspace where the user holds the GESTIONNAIRE (Animateur) role is included."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    raw_workspaces = [
        {"uuid": "ws-1", "name": "Test CGU", "isPersonalWorkspace": False},
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client,
                    mock_members,
                    raw_workspaces=raw_workspaces,
                    workspaces_with_role=[
                        {
                            "slug": "2137439",
                            "name": "Test CGU",
                            "role_code": "GESTIONNAIRE",
                        }
                    ],
                    portal_workspaces=[
                        {"slug": "2137439", "name": "Test CGU", "uuid": "ws-1"}
                    ],
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert len(result) == 1
    assert result[0].id == "ws-1"


def test_get_workspaces_filters_role_by_uuid_not_by_name(settings):
    """Homonym workspaces: only the one where the user is GESTIONNAIRE is listed.

    listerMesEspacesV2 has no uuid, so the role is joined to the GED uuid through
    getOngletTrie's slug.
    """
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    raw_workspaces = [
        {"uuid": "ws-a", "name": "Test CGU", "isPersonalWorkspace": False},
        {"uuid": "ws-b", "name": "Test CGU", "isPersonalWorkspace": False},
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client,
                    mock_members,
                    raw_workspaces=raw_workspaces,
                    workspaces_with_role=[
                        {
                            "slug": "2137439",
                            "name": "Test CGU",
                            "role_code": "GESTIONNAIRE",
                        },
                        {
                            "slug": "2137459",
                            "name": "Test CGU",
                            "role_code": "VISITEUR",
                        },
                    ],
                    portal_workspaces=[
                        {"slug": "2137439", "name": "Test CGU", "uuid": "ws-a"},
                        {"slug": "2137459", "name": "Test CGU", "uuid": "ws-b"},
                    ],
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert [ws.id for ws in result] == ["ws-a"]


def test_get_workspaces_excludes_personal_workspace_by_default(settings):
    """A personal workspace isn't offered for migration by default (issue #163)."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    settings.RESANA_MIGRATE_PERSONAL_WORKSPACES = False
    raw_workspaces = [
        {"uuid": "ws-1", "name": "Mon espace", "isPersonalWorkspace": True},
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client, mock_members, raw_workspaces=raw_workspaces
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert not result


def test_get_workspaces_includes_personal_workspace_when_setting_enabled(settings):
    """RESANA_MIGRATE_PERSONAL_WORKSPACES=True re-enables migrating personal workspaces."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    settings.RESANA_MIGRATE_PERSONAL_WORKSPACES = True
    raw_workspaces = [
        {"uuid": "ws-1", "name": "Mon espace", "isPersonalWorkspace": True},
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client, mock_members, raw_workspaces=raw_workspaces
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert len(result) == 1
    assert result[0].id == "ws-1"


def test_get_workspaces_excludes_workspace_absent_from_lister_mes_espaces(settings):
    """A workspace absent from listerMesEspacesV2 is excluded (safe default deny)."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    raw_workspaces = [
        {"uuid": "ws-1", "name": "Unknown to PHP portal", "isPersonalWorkspace": False},
    ]
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client,
                    mock_members,
                    raw_workspaces=raw_workspaces,
                    workspaces_with_role=[],
                )
                result = ResanaSourceBackend().get_workspaces(user)

    assert not result


# ---------------------------------------------------------------------------
# get_workspaces() — locked workspaces
# ---------------------------------------------------------------------------

_LOCKED_RAW_WORKSPACES = [
    {"uuid": "ws-locked", "name": "TEST - espace PLU", "isPersonalWorkspace": False},
]
_LOCKED_WORKSPACES = [
    {"slug": "2137438", "name": "TEST - espace PLU", "uuid": "ws-locked"},
]


def _get_workspaces_with_locked_role(settings, role_label=None, role_error=None):
    """Run get_workspaces() on one locked workspace whose role badge is mocked."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client,
                    mock_members,
                    raw_workspaces=_LOCKED_RAW_WORKSPACES,
                )
                mock_members.return_value.get_locked_workspaces.return_value = (
                    _LOCKED_WORKSPACES
                )
                get_role = mock_members.return_value.get_own_role_label
                get_role.return_value = role_label
                get_role.side_effect = role_error
                result = ResanaSourceBackend().get_workspaces(user)

    get_role.assert_called_once_with("2137438")
    return result


def test_get_workspaces_includes_locked_workspace_when_user_is_animateur(settings):
    """A locked workspace, missing from listerMesEspacesV2, is listed for its Animateur."""
    result = _get_workspaces_with_locked_role(settings, role_label="Animateur")

    assert [ws.id for ws in result] == ["ws-locked"]


def test_get_workspaces_sets_portal_id_of_locked_workspace(settings):
    """A locked workspace gets its portal id from listerMesEspaces.

    getOngletTrie omits it: without this id, the placeholder an org sync
    stored for the space is never merged into the GED row.
    """
    result = _get_workspaces_with_locked_role(settings, role_label="Animateur")

    assert [ws.portal_id for ws in result] == ["2137438"]


@pytest.mark.parametrize("role_label", ["Contributeur", "Lecteur"])
def test_get_workspaces_excludes_locked_workspace_when_user_is_not_animateur(
    settings, role_label
):
    """A locked workspace is not listed for a Contributeur or Lecteur."""
    result = _get_workspaces_with_locked_role(settings, role_label=role_label)

    assert not result


def test_get_workspaces_logs_unexpected_role_label(settings):
    """An unexpected role label excludes the workspace and is logged."""
    with patch("core.sources.resana.backend.logger") as mock_logger:
        result = _get_workspaces_with_locked_role(settings, role_label="Animatrice")

    assert not result
    mock_logger.warning.assert_called_once()
    assert "Animatrice" in mock_logger.warning.call_args.args


def test_get_workspaces_excludes_locked_workspace_when_role_is_unknown(settings):
    """A locked workspace without a readable role badge is excluded (fail closed)."""
    result = _get_workspaces_with_locked_role(settings, role_label=None)

    assert not result


def test_get_workspaces_excludes_locked_workspace_when_role_lookup_fails(settings):
    """An HTTP error while reading the role excludes the locked workspace only."""
    result = _get_workspaces_with_locked_role(
        settings, role_error=requests.HTTPError("500")
    )

    assert not result


def _run_get_workspaces(settings, *, raw_workspaces, locked_workspaces, **clients):
    """Run get_workspaces() and return (result, mocked ResanaMembersClient instance)."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    settings.RESANA_MIGRATE_PERSONAL_WORKSPACES = True
    user = MagicMock()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            with patch(
                "core.sources.resana.backend.ResanaMembersClient"
            ) as mock_members:
                _patch_get_workspaces_clients(
                    mock_client, mock_members, raw_workspaces=raw_workspaces, **clients
                )
                members = mock_members.return_value
                if isinstance(locked_workspaces, Exception):
                    members.get_locked_workspaces.side_effect = locked_workspaces
                else:
                    members.get_locked_workspaces.return_value = locked_workspaces
                members.get_own_role_label.return_value = "Animateur"
                result = ResanaSourceBackend().get_workspaces(user)

    return result, members


def test_get_workspaces_lists_unlocked_and_locked_managed_workspaces(settings):
    """Unlocked GESTIONNAIRE and locked Animateur workspaces are listed together."""
    result, _ = _run_get_workspaces(
        settings,
        raw_workspaces=[
            {"uuid": "ws-1", "name": "Ouvert", "isPersonalWorkspace": False},
            *_LOCKED_RAW_WORKSPACES,
        ],
        locked_workspaces=_LOCKED_WORKSPACES,
        workspaces_with_role=[
            {"slug": "slug-1", "name": "Ouvert", "role_code": "GESTIONNAIRE"}
        ],
        portal_workspaces=[{"slug": "slug-1", "name": "Ouvert", "uuid": "ws-1"}],
    )

    assert [ws.id for ws in result] == ["ws-1", "ws-locked"]


def test_get_workspaces_skips_role_lookup_for_locked_personal_workspace(settings):
    """The role page isn't fetched for a locked personal workspace."""
    result, members = _run_get_workspaces(
        settings,
        raw_workspaces=[
            {"uuid": "ws-locked", "name": "Perso", "isPersonalWorkspace": True}
        ],
        locked_workspaces=_LOCKED_WORKSPACES,
    )

    members.get_own_role_label.assert_not_called()
    assert [ws.id for ws in result] == ["ws-locked"]


def test_get_workspaces_skips_role_lookup_for_locked_workspace_absent_from_ged(
    settings,
):
    """The role page isn't fetched for a locked workspace the GED API doesn't list."""
    _, members = _run_get_workspaces(
        settings,
        raw_workspaces=[
            {"uuid": "ws-other", "name": "Autre", "isPersonalWorkspace": False}
        ],
        locked_workspaces=_LOCKED_WORKSPACES,
    )

    members.get_own_role_label.assert_not_called()


def test_get_workspaces_skips_locked_listing_when_all_workspaces_are_known(settings):
    """listerMesEspaces isn't called when no GED workspace is left to resolve."""
    _, members = _run_get_workspaces(
        settings,
        raw_workspaces=[
            {"uuid": "ws-1", "name": "Ouvert", "isPersonalWorkspace": False}
        ],
        locked_workspaces=_LOCKED_WORKSPACES,
        workspaces_with_role=[
            {"slug": "slug-1", "name": "Ouvert", "role_code": "GESTIONNAIRE"}
        ],
        portal_workspaces=[{"slug": "slug-1", "name": "Ouvert", "uuid": "ws-1"}],
    )

    members.get_locked_workspaces.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("down"),
        ValueError("not json"),
        AttributeError("'list' object has no attribute 'get'"),
        KeyError("id"),
        TypeError("bad payload"),
    ],
)
def test_get_workspaces_keeps_unlocked_workspaces_when_locked_listing_fails(
    settings, error
):
    """A failing locked-workspace listing doesn't break the whole listing."""
    result, _ = _run_get_workspaces(
        settings,
        raw_workspaces=[
            {"uuid": "ws-1", "name": "Ouvert", "isPersonalWorkspace": False},
            *_LOCKED_RAW_WORKSPACES,
        ],
        locked_workspaces=error,
        workspaces_with_role=[
            {"slug": "slug-1", "name": "Ouvert", "role_code": "GESTIONNAIRE"}
        ],
        portal_workspaces=[{"slug": "slug-1", "name": "Ouvert", "uuid": "ws-1"}],
    )

    assert [ws.id for ws in result] == ["ws-1"]


# ---------------------------------------------------------------------------
# get_workspace_structure()
# ---------------------------------------------------------------------------


def test_get_workspace_structure_stores_migration_user(settings):
    """get_workspace_structure() sets _user from workspace.migration_user before fetching."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    user = MagicMock()
    workspace = _make_workspace(user)
    backend = ResanaSourceBackend()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            mock_client.return_value.explore.return_value = []
            backend.get_workspace_structure(workspace)

    assert backend._user is user


def test_get_workspace_structure_flat_folder(settings):
    """get_workspace_structure() converts a single-level API response into SourceFolder with children and files."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    workspace = _make_workspace()

    def explore_side_effect(uuid):
        if uuid == workspace.source_id:
            return [
                {
                    "folders": [{"uuid": "folder-1", "name": "Documents"}],
                    "files": [
                        {"uuid": "file-1", "name": "readme", "extension": ".txt"}
                    ],
                }
            ]
        return []

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            mock_client.return_value.explore.side_effect = explore_side_effect
            result = ResanaSourceBackend().get_workspace_structure(workspace)

    assert isinstance(result, SourceFolder)
    assert len(result.children) == 1
    assert result.children[0].name == "Documents"
    assert len(result.files) == 1
    f = result.files[0]
    assert f.id == "file-1"
    assert f.name == "readme"
    assert f.extension == ".txt"
    assert f.download_url == "file-1"


def test_get_workspace_structure_unescapes_html_entities_in_names(settings):
    """Folder and file names from Resana are HTML-unescaped before use."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    workspace = _make_workspace()

    def explore_side_effect(uuid):
        if uuid == workspace.source_id:
            return [
                {
                    "folders": [
                        {"uuid": "folder-1", "name": "Suivi budg&eacute;taire &amp; RH"}
                    ],
                    "files": [
                        {
                            "uuid": "file-1",
                            "name": "Compte-rendu &lt;final&gt; d&#039;&eacute;quipe",
                            "extension": ".txt",
                        }
                    ],
                }
            ]
        return []

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            mock_client.return_value.explore.side_effect = explore_side_effect
            result = ResanaSourceBackend().get_workspace_structure(workspace)

    assert result.children[0].name == "Suivi budgétaire & RH"
    assert result.files[0].name == "Compte-rendu <final> d'équipe"


def test_get_workspace_structure_empty_workspace(settings):
    """get_workspace_structure() returns an empty SourceFolder when the API returns no members."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    workspace = _make_workspace()

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            mock_client.return_value.explore.return_value = []
            result = ResanaSourceBackend().get_workspace_structure(workspace)

    assert isinstance(result, SourceFolder)
    assert result.name == ""


def test_get_workspace_structure_normalises_extension_without_dot(settings):
    """Extensions returned without a leading dot are normalised to include one."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    workspace = _make_workspace()

    def explore_side_effect(uuid):
        if uuid == workspace.source_id:
            return [
                {
                    "folders": [],
                    "files": [{"uuid": "f1", "name": "photo", "extension": "jpg"}],
                }
            ]
        return []

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            mock_client.return_value.explore.side_effect = explore_side_effect
            result = ResanaSourceBackend().get_workspace_structure(workspace)

    assert result.files[0].extension == ".jpg"


def test_get_workspace_structure_recurses_into_subfolders(settings):
    """explore() must be called for each child folder UUID — not just the root."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    workspace = _make_workspace()

    def explore_side_effect(uuid):
        if uuid == workspace.source_id:
            return [
                {"folders": [{"uuid": "folder-1", "name": "Documents"}], "files": []}
            ]
        if uuid == "folder-1":
            return [
                {
                    "folders": [],
                    "files": [{"uuid": "file-2", "name": "report", "extension": "pdf"}],
                }
            ]
        return []

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            mock_client.return_value.explore.side_effect = explore_side_effect
            result = ResanaSourceBackend().get_workspace_structure(workspace)

    assert len(result.children) == 1
    subfolder = result.children[0]
    assert subfolder.name == "Documents"
    assert len(subfolder.files) == 1
    assert subfolder.files[0].name == "report"
    assert subfolder.files[0].extension == ".pdf"
    mock_client.return_value.explore.assert_any_call("folder-1")


def test_get_workspace_structure_deep_nesting(settings):
    """Two levels of subfolders are fully explored recursively."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    workspace = _make_workspace()

    def explore_side_effect(uuid):
        if uuid == workspace.source_id:
            return [{"folders": [{"uuid": "lvl1", "name": "Level1"}], "files": []}]
        if uuid == "lvl1":
            return [{"folders": [{"uuid": "lvl2", "name": "Level2"}], "files": []}]
        if uuid == "lvl2":
            return [
                {
                    "folders": [],
                    "files": [{"uuid": "f1", "name": "deep", "extension": "txt"}],
                }
            ]
        return []

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            mock_client.return_value.explore.side_effect = explore_side_effect
            result = ResanaSourceBackend().get_workspace_structure(workspace)

    lvl1 = result.children[0]
    assert lvl1.name == "Level1"
    lvl2 = lvl1.children[0]
    assert lvl2.name == "Level2"
    assert len(lvl2.files) == 1
    assert lvl2.files[0].name == "deep"


def test_get_workspace_structure_empty_subfolder_does_not_crash(settings):
    """A subfolder whose explore returns [] yields an empty SourceFolder."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    workspace = _make_workspace()

    def explore_side_effect(uuid):
        if uuid == workspace.source_id:
            return [{"folders": [{"uuid": "empty-f", "name": "Empty"}], "files": []}]
        return []

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            mock_client.return_value.explore.side_effect = explore_side_effect
            result = ResanaSourceBackend().get_workspace_structure(workspace)

    assert len(result.children) == 1
    assert result.children[0].name == "Empty"
    assert result.children[0].files == []
    assert result.children[0].children == []


# ---------------------------------------------------------------------------
# download_file()
# ---------------------------------------------------------------------------


def test_download_file_uses_stored_user(settings):
    """download_file() authenticates with the stored user and delegates to InterstisClient."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    user = MagicMock()
    backend = ResanaSourceBackend()
    backend._user = user
    source_file = SourceFile(
        id="file-uuid", name="doc", extension=".pdf", download_url="file-uuid"
    )

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.InterstisClient") as mock_client:
            backend.download_file(source_file, "/tmp/doc.pdf")

    mock_tm.assert_called_once_with(user)
    mock_client.return_value.download_file.assert_called_once_with(
        "file-uuid", "/tmp/doc.pdf"
    )


def test_download_file_raises_when_no_user_set(settings):
    """download_file() raises RuntimeError when no user context has been set."""
    settings.RESANA_API_ENDPOINT = "https://resana.example.com/api"
    source_file = SourceFile(
        id="file-uuid", name="doc", extension=".pdf", download_url="file-uuid"
    )
    backend = ResanaSourceBackend()

    with pytest.raises(RuntimeError, match="No user context"):
        backend.download_file(source_file, "/tmp/doc.pdf")


# ---------------------------------------------------------------------------
# prepare_export()
# ---------------------------------------------------------------------------


def _patch_members_client(mock_cls, slug="2137419", members=None, is_locked=False):
    mock_cls.return_value.find_slug_by_workspace_uuid.return_value = slug
    mock_cls.return_value.list_workspace_members.return_value = members or []
    mock_cls.return_value.is_workspace_locked.return_value = is_locked


def test_prepare_export_populates_members_when_workspace_found(settings):
    """prepare_export() sets workspace.members from the resolved slug's member list."""
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    workspace = _make_workspace()
    workspace.title = "TEST Worskspace"
    members = [
        {"name": "Dupont", "firstName": "Jean", "email": "jean.dupont@example.test"}
    ]

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.ResanaMembersClient") as mock_client:
            _patch_members_client(mock_client, members=members)
            ResanaSourceBackend().prepare_export(workspace, "/tmp/workdir")

    assert workspace.members == members
    workspace.save.assert_called_once()


def test_prepare_export_resolves_slug_by_workspace_source_id(settings):
    """prepare_export() looks up the PHP slug using the GED UUID, not the title."""
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    workspace = _make_workspace()
    workspace.title = "TEST Worskspace"

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.ResanaMembersClient") as mock_client:
            _patch_members_client(mock_client)
            ResanaSourceBackend().prepare_export(workspace, "/tmp/workdir")

    mock_client.return_value.find_slug_by_workspace_uuid.assert_called_once_with(
        "ws-uuid"
    )


def test_prepare_export_does_nothing_when_slug_not_found(settings):
    """prepare_export() leaves workspace.members untouched when no matching slug is found."""
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    workspace = _make_workspace()
    workspace.title = "Unknown workspace"

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        with patch("core.sources.resana.backend.ResanaMembersClient") as mock_client:
            _patch_members_client(mock_client, slug=None)
            ResanaSourceBackend().prepare_export(workspace, "/tmp/workdir")

    mock_client.return_value.list_workspace_members.assert_not_called()
    workspace.save.assert_not_called()


def test_prepare_export_logs_warning_when_slug_not_found(settings):
    """An unresolved slug must not be silent: members are skipped, so say so."""
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    workspace = _make_workspace()

    with (
        patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm,
        patch("core.sources.resana.backend.ResanaMembersClient") as mock_client,
        patch("core.sources.resana.backend.logger") as mock_logger,
    ):
        mock_tm.return_value.get_valid_token.return_value = "tok"
        _patch_members_client(mock_client, slug=None)
        ResanaSourceBackend().prepare_export(workspace, "/tmp/workdir")

    mock_logger.warning.assert_called_once()
    assert "ws-uuid" in mock_logger.warning.call_args[0]


def test_prepare_export_uses_migration_user_token(settings):
    """prepare_export() authenticates via the workspace's migration_user."""
    settings.RESANA_WEB_ENDPOINT = "https://resana-web.example.test"
    user = MagicMock()
    workspace = _make_workspace(user)
    workspace.title = "TEST Worskspace"

    with patch("core.sources.resana.backend.ResanaTokenManager") as mock_tm:
        mock_tm.return_value.get_valid_token.return_value = "tok"
        mock_tm.return_value.get_session_id.return_value = "sess-id"
        mock_tm.return_value.get_csrf_token.return_value = "csrf-value"
        with patch("core.sources.resana.backend.ResanaMembersClient") as mock_client:
            _patch_members_client(mock_client)
            ResanaSourceBackend().prepare_export(workspace, "/tmp/workdir")

    mock_tm.assert_called_once_with(user)
    mock_client.assert_called_once_with(
        access_token="tok",
        session_id="sess-id",
        csrf_token="csrf-value",
        base_url="https://resana-web.example.test",
    )
