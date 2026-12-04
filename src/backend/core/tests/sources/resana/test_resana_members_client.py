"""Tests for ResanaMembersClient — reads workspace members from the Resana PHP portal.

The access token, PHPSESSID and CSRF token are all sourced from the resana-migrator
bridge response (see ResanaTokenManager), not scraped from JWT claims or HTML pages.
"""

from concurrent.futures import ThreadPoolExecutor  # pylint: disable=no-name-in-module
from unittest.mock import MagicMock, patch

import pytest
import requests

from core.sources.resana.resana_members_client import ResanaMembersClient

BASE_URL = "https://resana-web.example.test"
SLUG = "2137419"
PHP_SESSION_ID = "fdbcdafa71a19f7ef05c7562aef9cd29"
CSRF_TOKEN = "abc123def"
ACCESS_TOKEN = "the-interstis-access-token"

_ONGLET_TRIE_RESPONSE = {
    "tabData": [
        {
            "id": -1,
            "tabPerimetres": [
                {"id": "2137428", "nom": "Coucou", "uuid": "02-01-uuid-coucou"},
                {"id": "2137419", "nom": "TEST Worskspace", "uuid": "02-01-uuid-test"},
            ],
        },
        {
            "id": 1,
            "tabPerimetres": [
                {"id": "2137438", "nom": "Autre", "uuid": "02-01-uuid-autre"}
            ],
        },
    ]
}

_LISTER_MES_ESPACES_LOCKED_RESPONSE = {
    "tabData": [
        {
            "tabPerimetres": [
                {
                    "id": "2137454",
                    "nom": "TEST Worskspace[1]",
                    "uuid": "02-01-uuid-locked",
                },
            ]
        }
    ]
}


def _make_client():
    """Build a ResanaMembersClient with a mocked underlying RetryingSession."""
    with patch("core.sources.resana.resana_members_client.RetryingSession"):
        client = ResanaMembersClient(
            access_token=ACCESS_TOKEN,
            session_id=PHP_SESSION_ID,
            csrf_token=CSRF_TOKEN,
            base_url=BASE_URL,
        )
    client.session = MagicMock()
    client.session.get.return_value.status_code = 200
    return client


# ---------------------------------------------------------------------------
# Constructor
# ---------------------------------------------------------------------------


def test_init_sets_access_token_cookie():
    """Constructor sets the interstis_access cookie with the provided token."""
    with patch(
        "core.sources.resana.resana_members_client.RetryingSession"
    ) as mock_session:
        ResanaMembersClient(
            access_token=ACCESS_TOKEN,
            session_id=PHP_SESSION_ID,
            csrf_token=CSRF_TOKEN,
            base_url=BASE_URL,
        )

    mock_session.return_value.cookies.set.assert_any_call(
        "interstis_access", ACCESS_TOKEN
    )


def test_init_sets_php_session_id_cookie_from_argument():
    """Constructor sets PHPSESSID from the session_id argument, not a decoded JWT."""
    with patch(
        "core.sources.resana.resana_members_client.RetryingSession"
    ) as mock_session:
        ResanaMembersClient(
            access_token=ACCESS_TOKEN,
            session_id=PHP_SESSION_ID,
            csrf_token=CSRF_TOKEN,
            base_url=BASE_URL,
        )

    mock_session.return_value.cookies.set.assert_any_call("PHPSESSID", PHP_SESSION_ID)


def test_init_sets_xhr_header():
    """Constructor adds the X-Requested-With: XMLHttpRequest header."""
    with patch(
        "core.sources.resana.resana_members_client.RetryingSession"
    ) as mock_session:
        ResanaMembersClient(
            access_token=ACCESS_TOKEN,
            session_id=PHP_SESSION_ID,
            csrf_token=CSRF_TOKEN,
            base_url=BASE_URL,
        )

    mock_session.return_value.headers.__setitem__.assert_any_call(
        "X-Requested-With", "XMLHttpRequest"
    )


def test_init_sets_csrf_header_from_argument():
    """Constructor sets X-CSRF-TOKEN from the csrf_token argument, no HTML scraping involved."""
    with patch(
        "core.sources.resana.resana_members_client.RetryingSession"
    ) as mock_session:
        ResanaMembersClient(
            access_token=ACCESS_TOKEN,
            session_id=PHP_SESSION_ID,
            csrf_token=CSRF_TOKEN,
            base_url=BASE_URL,
        )

    mock_session.return_value.headers.__setitem__.assert_any_call(
        "X-CSRF-TOKEN", CSRF_TOKEN
    )


def test_init_uses_a_retrying_session_with_resana_settings():
    """Constructor builds a RetryingSession driven by the RESANA_RETRY_* settings."""
    with patch(
        "core.sources.resana.resana_members_client.RetryingSession"
    ) as mock_session:
        ResanaMembersClient(
            access_token=ACCESS_TOKEN,
            session_id=PHP_SESSION_ID,
            csrf_token=CSRF_TOKEN,
            base_url=BASE_URL,
        )

    mock_session.assert_called_once()
    assert mock_session.call_args[0][0] == "RESANA"


def test_init_requires_keyword_arguments():
    """Positional args are rejected: four same-typed strings are too easy to transpose."""
    with patch("core.sources.resana.resana_members_client.RetryingSession"):
        with pytest.raises(TypeError):
            ResanaMembersClient(  # pylint: disable=missing-kwoa,too-many-function-args
                ACCESS_TOKEN, PHP_SESSION_ID, CSRF_TOKEN, BASE_URL
            )


# ---------------------------------------------------------------------------
# get_workspaces() — Endpoint 0 (getOngletTrie)
# ---------------------------------------------------------------------------


def test_get_workspaces_posts_to_get_onglet_trie_without_a_prior_get():
    """get_workspaces() POSTs directly to getOngletTrie, no CSRF page fetch beforehand."""
    client = _make_client()
    client.session.post.return_value.json.return_value = _ONGLET_TRIE_RESPONSE

    client.get_workspaces()

    client.session.get.assert_not_called()
    client.session.post.assert_called_once_with(
        f"{BASE_URL}/public/perimetre/getOngletTrie", timeout=30, retry=True
    )


def test_get_workspaces_flattens_tabs_into_slug_name_uuid_dicts():
    """get_workspaces() flattens all tabData[].tabPerimetres into {slug, name, uuid} dicts."""
    client = _make_client()
    client.session.post.return_value.json.return_value = _ONGLET_TRIE_RESPONSE

    result = client.get_workspaces()

    assert result == [
        {"slug": "2137428", "name": "Coucou", "uuid": "02-01-uuid-coucou"},
        {"slug": "2137419", "name": "TEST Worskspace", "uuid": "02-01-uuid-test"},
        {"slug": "2137438", "name": "Autre", "uuid": "02-01-uuid-autre"},
    ]


def test_get_workspaces_defaults_missing_uuid_to_none():
    """A workspace without a uuid field (absent in Resana's base) gets uuid None."""
    client = _make_client()
    client.session.post.return_value.json.return_value = {
        "tabData": [{"tabPerimetres": [{"id": "2137428", "nom": "Coucou"}]}]
    }

    result = client.get_workspaces()

    assert result == [{"slug": "2137428", "name": "Coucou", "uuid": None}]


# ---------------------------------------------------------------------------
# get_locked_workspaces() — Endpoint 0bis (listerMesEspaces, archiveUnique)
# ---------------------------------------------------------------------------


def test_get_locked_workspaces_posts_to_lister_mes_espaces_with_archive_unique():
    """get_locked_workspaces() POSTs archiveUnique=1 to listerMesEspaces."""
    client = _make_client()
    client.session.post.return_value.json.return_value = (
        _LISTER_MES_ESPACES_LOCKED_RESPONSE
    )

    client.get_locked_workspaces()

    client.session.post.assert_called_once_with(
        f"{BASE_URL}/public/perimetre/listerMesEspaces",
        data={"archiveUnique": "1"},
        timeout=30,
        retry=True,
    )


def test_get_locked_workspaces_flattens_tabs_into_slug_name_uuid_dicts():
    """get_locked_workspaces() flattens tabData[].tabPerimetres like get_workspaces()."""
    client = _make_client()
    client.session.post.return_value.json.return_value = (
        _LISTER_MES_ESPACES_LOCKED_RESPONSE
    )

    result = client.get_locked_workspaces()

    assert result == [
        {"slug": "2137454", "name": "TEST Worskspace[1]", "uuid": "02-01-uuid-locked"}
    ]


# ---------------------------------------------------------------------------
# is_workspace_locked()
# ---------------------------------------------------------------------------


def test_is_workspace_locked_returns_true_when_slug_in_locked_list():
    """is_workspace_locked() is True when the slug appears in get_locked_workspaces()."""
    client = _make_client()
    client.session.post.return_value.json.return_value = (
        _LISTER_MES_ESPACES_LOCKED_RESPONSE
    )

    assert client.is_workspace_locked("2137454") is True


def test_is_workspace_locked_returns_false_when_slug_not_in_locked_list():
    """is_workspace_locked() is False when the slug is absent from the locked list."""
    client = _make_client()
    client.session.post.return_value.json.return_value = (
        _LISTER_MES_ESPACES_LOCKED_RESPONSE
    )

    assert client.is_workspace_locked("2137419") is False


def test_is_workspace_locked_returns_false_when_no_workspaces_locked():
    """is_workspace_locked() is False when the locked list is empty."""
    client = _make_client()
    client.session.post.return_value.json.return_value = {"tabData": []}

    assert client.is_workspace_locked("2137419") is False


def test_is_workspace_locked_posts_to_lister_mes_espaces():
    """is_workspace_locked() reuses get_locked_workspaces()'s endpoint, not a new one."""
    client = _make_client()
    client.session.post.return_value.json.return_value = {"tabData": []}

    client.is_workspace_locked("2137419")

    client.session.post.assert_called_once_with(
        f"{BASE_URL}/public/perimetre/listerMesEspaces",
        data={"archiveUnique": "1"},
        timeout=30,
        retry=True,
    )


# ---------------------------------------------------------------------------
# find_slug_by_workspace_uuid()
# ---------------------------------------------------------------------------


def test_find_slug_by_workspace_uuid_returns_matching_slug():
    """find_slug_by_workspace_uuid() returns the PHP slug for the matching GED UUID."""
    client = _make_client()
    client.session.post.return_value.json.return_value = _ONGLET_TRIE_RESPONSE

    result = client.find_slug_by_workspace_uuid("02-01-uuid-test")

    assert result == "2137419"


def test_find_slug_by_workspace_uuid_picks_right_workspace_among_homonyms():
    """Two workspaces sharing a name are told apart by their UUID (#215)."""
    client = _make_client()
    client.session.post.return_value.json.return_value = {
        "tabData": [
            {
                "tabPerimetres": [
                    {"id": "2137439", "nom": "Test CGU", "uuid": "02-01-uuid-cgu-a"},
                    {"id": "2137459", "nom": "Test CGU", "uuid": "02-01-uuid-cgu-b"},
                ]
            }
        ]
    }

    result = client.find_slug_by_workspace_uuid("02-01-uuid-cgu-b")

    assert result == "2137459"


def test_find_slug_by_workspace_uuid_returns_none_when_not_found_anywhere():
    """find_slug_by_workspace_uuid() returns None when no unlocked or locked workspace matches."""
    client = _make_client()

    def post_side_effect(url, **_kwargs):
        response = MagicMock()
        if url.endswith("/getOngletTrie"):
            response.json.return_value = _ONGLET_TRIE_RESPONSE
        elif url.endswith("/listerMesEspaces"):
            response.json.return_value = _LISTER_MES_ESPACES_LOCKED_RESPONSE
        return response

    client.session.post.side_effect = post_side_effect

    result = client.find_slug_by_workspace_uuid("02-01-uuid-unknown")

    assert result is None


def test_find_slug_by_workspace_uuid_does_not_check_locked_workspaces_when_found_unlocked():
    """find_slug_by_workspace_uuid() short-circuits before hitting listerMesEspaces."""
    client = _make_client()
    client.session.post.return_value.json.return_value = _ONGLET_TRIE_RESPONSE

    client.find_slug_by_workspace_uuid("02-01-uuid-test")

    client.session.post.assert_called_once_with(
        f"{BASE_URL}/public/perimetre/getOngletTrie", timeout=30, retry=True
    )


def test_find_slug_by_workspace_uuid_falls_back_to_locked_workspaces():
    """find_slug_by_workspace_uuid() finds a locked workspace missing from getOngletTrie (#169)."""
    client = _make_client()

    def post_side_effect(url, **_kwargs):
        response = MagicMock()
        if url.endswith("/getOngletTrie"):
            response.json.return_value = _ONGLET_TRIE_RESPONSE
        elif url.endswith("/listerMesEspaces"):
            response.json.return_value = _LISTER_MES_ESPACES_LOCKED_RESPONSE
        return response

    client.session.post.side_effect = post_side_effect

    result = client.find_slug_by_workspace_uuid("02-01-uuid-locked")

    assert result == "2137454"


# ---------------------------------------------------------------------------
# list_workspace_members() — listerUtilisateurByPerimetreAndGroupe
# ---------------------------------------------------------------------------


def test_list_workspace_members_visits_consulter_page_first():
    """list_workspace_members() still visits consulter/{slug} first (mandatory legacy constraint)."""
    client = _make_client()
    client.session.post.return_value.json.return_value = []

    client.list_workspace_members(SLUG)

    client.session.get.assert_called_once_with(
        f"{BASE_URL}/public/perimetre/consulter/{SLUG}", timeout=30
    )


def test_list_workspace_members_posts_id_perimetre_and_charger_all():
    """list_workspace_members() POSTs id_perimetre and chargerAllUtilisateurs=1."""
    client = _make_client()
    client.session.post.return_value.json.return_value = []

    client.list_workspace_members(SLUG)

    client.session.post.assert_called_once_with(
        f"{BASE_URL}/public/utilisateur/listerUtilisateurByPerimetreAndGroupe",
        data={"id_perimetre": SLUG, "chargerAllUtilisateurs": "1"},
        timeout=30,
        retry=True,
    )


def test_list_workspace_members_extracts_name_firstname_email():
    """list_workspace_members() maps each flat entry to {name, firstName, email}."""
    client = _make_client()
    client.session.post.return_value.json.return_value = [
        {
            "id": "1234567",
            "nom": "Dupont",
            "prenom": "Jean",
            "mail_inscription": "jean.dupont@example.test",
        }
    ]

    result = client.list_workspace_members(SLUG)

    assert result == [
        {
            "name": "Dupont",
            "firstName": "Jean",
            "email": "jean.dupont@example.test",
        }
    ]


def test_list_workspace_members_empty_when_no_members():
    """list_workspace_members() returns an empty list when the API returns no entries."""
    client = _make_client()
    client.session.post.return_value.json.return_value = []

    result = client.list_workspace_members(SLUG)

    assert result == []


# ---------------------------------------------------------------------------
# get_workspaces_with_role() — listerMesEspacesV2, role resolved server-side
# ---------------------------------------------------------------------------

_LISTER_MES_ESPACES_V2_RESPONSE = {
    "tabData": [
        {
            "id": "GESTIONNAIRE",
            "libelle": "Animateur",
            "tabPerimetres": [
                {
                    "id": "2137419",
                    "nom": "TEST Worskspace",
                    "profilDroitCode": "GESTIONNAIRE",
                    "profilDroitLibelle": "Animateur",
                }
            ],
        },
        {
            "id": "CONTRIBUTEUR",
            "libelle": "Contributeur",
            "tabPerimetres": [
                {
                    "id": "2137455",
                    "nom": "groupe1",
                    "profilDroitCode": "CONTRIBUTEUR",
                    "profilDroitLibelle": "Contributeur",
                }
            ],
        },
        {
            "id": "VISITEUR",
            "libelle": "Lecteur",
            "tabPerimetres": [
                {
                    "id": "2137456",
                    "nom": "groupe2",
                    "profilDroitCode": "VISITEUR",
                    "profilDroitLibelle": "Lecteur",
                }
            ],
        },
    ]
}


def test_get_workspaces_with_role_gets_lister_mes_espaces_v2_with_sorting_param():
    """get_workspaces_with_role() GETs listerMesEspacesV2 grouped by role tab."""
    client = _make_client()
    client.session.get.return_value.json.return_value = _LISTER_MES_ESPACES_V2_RESPONSE

    client.get_workspaces_with_role()

    client.session.get.assert_called_once_with(
        f"{BASE_URL}/public/perimetre/listerMesEspacesV2",
        params={"sorting": "TRIE_GROUPE_UTILISATEUR"},
        timeout=30,
    )


def test_get_workspaces_with_role_flattens_tabs_with_their_role_code():
    """get_workspaces_with_role() flattens all tabs into {slug, name, role_code} dicts."""
    client = _make_client()
    client.session.get.return_value.json.return_value = _LISTER_MES_ESPACES_V2_RESPONSE

    result = client.get_workspaces_with_role()

    assert result == [
        {"slug": "2137419", "name": "TEST Worskspace", "role_code": "GESTIONNAIRE"},
        {"slug": "2137455", "name": "groupe1", "role_code": "CONTRIBUTEUR"},
        {"slug": "2137456", "name": "groupe2", "role_code": "VISITEUR"},
    ]


def test_get_workspaces_with_role_empty_when_no_tabs():
    """get_workspaces_with_role() returns an empty list when the API returns no tabs."""
    client = _make_client()
    client.session.get.return_value.json.return_value = {}

    result = client.get_workspaces_with_role()

    assert result == []


# ---------------------------------------------------------------------------
# get_own_role_label() — role badge in the consulter page header
# ---------------------------------------------------------------------------

_CONSULTER_PAGE_TEMPLATE = """
<div class="ic-layout-header__user">
    <p class="ic-layout-header__user-name">POC DINUM</p>
    <p class="ic-layout-header__user-status ifs-13 iitalic">{label}</p>
</div>
"""

_LOGIN_PAGE = "<html><head><title>Connexion</title></head><body></body></html>"


def test_get_own_role_label_gets_consulter_page():
    """get_own_role_label() GETs the workspace's consulter page."""
    client = _make_client()
    client.session.get.return_value.text = _CONSULTER_PAGE_TEMPLATE.format(
        label="Animateur"
    )

    client.get_own_role_label(SLUG)

    client.session.get.assert_called_once_with(
        f"{BASE_URL}/public/perimetre/consulter/{SLUG}",
        timeout=30,
        allow_redirects=False,
    )


@pytest.mark.parametrize("label", ["Animateur", "Contributeur", "Lecteur"])
def test_get_own_role_label_returns_header_badge(label):
    """get_own_role_label() returns the role badge shown in the page header."""
    client = _make_client()
    client.session.get.return_value.text = _CONSULTER_PAGE_TEMPLATE.format(label=label)

    assert client.get_own_role_label(SLUG) == label


def test_get_own_role_label_returns_none_without_badge():
    """get_own_role_label() returns None when the page has no role badge (login page)."""
    client = _make_client()
    client.session.get.return_value.text = _LOGIN_PAGE

    assert client.get_own_role_label(SLUG) is None


def test_get_own_role_label_raises_on_http_error():
    """get_own_role_label() propagates HTTP errors."""
    client = _make_client()
    client.session.get.return_value.raise_for_status.side_effect = requests.HTTPError(
        "500"
    )

    with pytest.raises(requests.HTTPError):
        client.get_own_role_label(SLUG)


@pytest.mark.parametrize("label", ["", "<span>Animateur</span>"])
def test_get_own_role_label_returns_none_for_empty_or_nested_badge(label):
    """get_own_role_label() returns None when the badge has no direct text."""
    client = _make_client()
    client.session.get.return_value.text = _CONSULTER_PAGE_TEMPLATE.format(label=label)

    assert client.get_own_role_label(SLUG) is None


def test_get_own_role_label_unescapes_html_entities():
    """get_own_role_label() decodes HTML entities in the badge text."""
    client = _make_client()
    client.session.get.return_value.text = _CONSULTER_PAGE_TEMPLATE.format(
        label="Anim&#97;teur"
    )

    assert client.get_own_role_label(SLUG) == "Animateur"


def test_get_own_role_label_returns_none_on_redirect():
    """get_own_role_label() ignores a redirect, whose target may show another workspace's badge."""
    client = _make_client()
    client.session.get.return_value.status_code = 302
    client.session.get.return_value.text = _CONSULTER_PAGE_TEMPLATE.format(
        label="Animateur"
    )

    assert client.get_own_role_label(SLUG) is None


# Header of the redesigned portal, where the role sits in a tooltip.
_TOOLTIP_CONSULTER_PAGE_TEMPLATE = """
<cl-header-sr show-search="">
    <div slot="header-title" class="cl-header-workspace-wrapper">
        <cl-tooltip-sr tooltip-title="Paramétrages de l’espace" placement="right">
            <button id="cl-header-workspace-administration" data-visible="false">
                <i class="ph-bold ph-gear"></i>
            </button>
        </cl-tooltip-sr>
        <cl-tooltip-sr tooltip-title="{title}" placement="right" open-delay="0">
            <span class="cl-content-body-s cl-weight-medium">{label}</span>
        </cl-tooltip-sr>
    </div>
</cl-header-sr>
"""


@pytest.mark.parametrize("label", ["Animateur", "Contributeur", "Lecteur"])
def test_get_own_role_label_returns_tooltip_badge(label):
    """get_own_role_label() returns the role shown in the redesigned header's tooltip."""
    client = _make_client()
    client.session.get.return_value.text = _TOOLTIP_CONSULTER_PAGE_TEMPLATE.format(
        title="Rôle dans l’espace", label=label
    )

    assert client.get_own_role_label(SLUG) == label


@pytest.mark.parametrize(
    "title",
    [
        "Rôle dans l'espace",
        "Rôle dans l&rsquo;espace",
        "Rôle dans l&#8217;espace",
        "R&ocirc;le dans l&#39;espace",
    ],
)
def test_get_own_role_label_accepts_tooltip_title_spellings(title):
    """get_own_role_label() matches the role tooltip whatever the apostrophe or accent encoding."""
    client = _make_client()
    client.session.get.return_value.text = _TOOLTIP_CONSULTER_PAGE_TEMPLATE.format(
        title=title, label="Animateur"
    )

    assert client.get_own_role_label(SLUG) == "Animateur"


def test_get_own_role_label_returns_none_for_empty_tooltip_badge():
    """get_own_role_label() returns None when the role tooltip has no text."""
    client = _make_client()
    client.session.get.return_value.text = _TOOLTIP_CONSULTER_PAGE_TEMPLATE.format(
        title="Rôle dans l’espace", label=""
    )

    assert client.get_own_role_label(SLUG) is None


def test_get_own_role_label_unescapes_tooltip_badge():
    """get_own_role_label() decodes HTML entities in the role tooltip text."""
    client = _make_client()
    client.session.get.return_value.text = _TOOLTIP_CONSULTER_PAGE_TEMPLATE.format(
        title="Rôle dans l’espace", label="Anim&#97;teur"
    )

    assert client.get_own_role_label(SLUG) == "Animateur"


# ---------------------------------------------------------------------------
# Retry on transient errors, through the real RetryingSession
# ---------------------------------------------------------------------------


def _real_client():
    return ResanaMembersClient(
        access_token=ACCESS_TOKEN,
        session_id=PHP_SESSION_ID,
        csrf_token=CSRF_TOKEN,
        base_url=BASE_URL,
    )


def _ok_json_response(payload):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = payload
    return response


@pytest.fixture(name="base_request")
def fixture_base_request():
    """Mock the requests.Session.request wrapped by RetryingSession, without sleeping."""
    with (
        patch("tenacity.nap.time.sleep"),
        patch.object(requests.Session, "request") as mock_request,
    ):
        yield mock_request


def test_get_workspaces_read_only_post_is_retried_on_timeout(base_request):
    """getOngletTrie only reads, so a timed out POST is replayed."""
    base_request.side_effect = [
        requests.Timeout("read timed out"),
        _ok_json_response(_ONGLET_TRIE_RESPONSE),
    ]

    workspaces = _real_client().get_workspaces()

    assert base_request.call_count == 2
    assert len(workspaces) == 3


def test_list_workspace_members_is_retried_on_server_error(base_request):
    """A 5xx on the members listing is replayed instead of failing the export."""
    base_request.side_effect = [
        _ok_json_response({}),
        MagicMock(status_code=502),
        _ok_json_response([]),
    ]

    assert not _real_client().list_workspace_members(SLUG)
    assert base_request.call_count == 3


def test_each_worker_thread_gets_its_own_session_with_the_same_credentials():
    """Worker threads do not share the requests.Session of the building thread."""
    client = _real_client()
    seen = []

    def grab():
        seen.append((client.session, client.session))

    with ThreadPoolExecutor(max_workers=2) as pool:
        pool.submit(grab).result()

    worker_session, again = seen[0]
    assert worker_session is again
    assert worker_session is not client.session
    assert worker_session.cookies.get("PHPSESSID") == PHP_SESSION_ID
    assert worker_session.cookies.get("interstis_access") == ACCESS_TOKEN
    assert worker_session.headers["X-CSRF-TOKEN"] == CSRF_TOKEN
