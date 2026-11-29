"""
Tests for routing Home Assistant's own image endpoints to its internal URL.

The scenario (issue #41): the frontend is opened through an external hostname
behind an authenticating reverse proxy, so the registered source carries that
hostname. Fetching it server-side returns the proxy's login page. The fetch must
go to Home Assistant's internal base URL instead, reusing only path and query.
"""

from __future__ import annotations

import socket

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.image_proxy.const import DOMAIN
from custom_components.image_proxy.fetch import (
    FetchFailedError,
    FetchRejectedError,
    fetch_image,
)
from custom_components.image_proxy.selfhost import (
    internal_fetch_url,
    is_self_hosted_path,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32

INTERNAL = "http://ha.internal:8123"
INTERNAL_ORIGIN = ("http", "ha.internal", 8123)

# A real shape from the issue: a doubly percent-encoded content id plus a token.
PROXY_PATH = (
    "/api/media_player_proxy/media_player.main/browse_media/track/"
    "x-sonos-http:A0DvPDnowsLnj0OKyk74.mp3%3Fsid=151&flags=32&sn=1"
)
PROXY_QUERY = "token=a52e26bd5fee67a476fd6bdbc4ce45407e6ae3361de052789be239075e1493a8"
PATH_AND_QUERY = f"{PROXY_PATH}?{PROXY_QUERY}"
EXTERNAL_SRC = f"https://ha.external.example{PATH_AND_QUERY}"
INTERNAL_URL = f"{INTERNAL}{PATH_AND_QUERY}"


@pytest.fixture
def fake_dns(hass, monkeypatch):
    """Patch getaddrinfo to resolve only mapped hosts and record every lookup."""
    mapping: dict[str, str] = {}
    lookups: list[str] = []

    async def _getaddrinfo(host, port, *args, **kwargs):
        lookups.append(host)
        ip = mapping.get(host)
        if ip is None:
            msg = f"no fake DNS entry for {host}"
            raise OSError(msg)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr(hass.loop, "getaddrinfo", _getaddrinfo)
    mapping["lookups"] = lookups  # type: ignore[assignment]
    return mapping


@pytest.fixture
def internal_url(hass):
    """Configure Home Assistant's internal URL."""
    hass.config.internal_url = INTERNAL
    return INTERNAL


def _requested(aioclient_mock) -> list[str]:
    """Return every URL the HTTP layer was asked for, in order."""
    return [str(call[1]) for call in aioclient_mock.mock_calls]


def _mock_png(aioclient_mock, url: str) -> None:
    aioclient_mock.get(url, content=PNG, headers={"Content-Type": "image/png"})


async def test_external_host_proxy_url_fetched_via_internal_base(
    hass, internal_url, fake_dns, aioclient_mock
):
    # The external hostname answers with the auth proxy's login page. If the
    # fetch went there, it would fail on the content type.
    aioclient_mock.get(
        EXTERNAL_SRC,
        content=b"<html>login</html>",
        headers={"Content-Type": "text/html;charset=UTF-8"},
    )
    _mock_png(aioclient_mock, INTERNAL_URL)

    content_type, data = await fetch_image(hass, EXTERNAL_SRC)

    assert (content_type, data) == ("image/png", PNG)
    # Exactly one request, to the internal base, path and query untouched.
    assert _requested(aioclient_mock) == [INTERNAL_URL]
    # The external host was never even resolved.
    assert fake_dns["lookups"] == []


async def test_path_and_query_preserved_exactly(hass, internal_url):
    url, origin = internal_fetch_url(hass, EXTERNAL_SRC)
    assert url == INTERNAL_URL
    assert url.removeprefix(INTERNAL) == PATH_AND_QUERY
    assert origin == INTERNAL_ORIGIN


async def test_internal_private_address_needs_no_allowlisting(
    hass, fake_dns, aioclient_mock
):
    # The internal base is a private IP and a host allowlist is configured that
    # does not include it. The self-hosted target is still fetched.
    hass.config.internal_url = "http://192.168.1.10:8123"
    target = f"http://192.168.1.10:8123{PATH_AND_QUERY}"
    _mock_png(aioclient_mock, target)

    content_type, _ = await fetch_image(
        hass, EXTERNAL_SRC, host_allowlist=["*.sndcdn.com"]
    )

    assert content_type == "image/png"
    assert _requested(aioclient_mock) == [target]


@pytest.mark.parametrize(
    "src",
    [
        "https://cdn.example/art.png",
        # A third-party URL that merely mentions an HA path elsewhere.
        "https://cdn.example/art.png?next=/api/media_player_proxy/x",
        "https://cdn.example/x/api/media_player_proxy/y.png",
    ],
)
async def test_third_party_url_unchanged(
    hass, internal_url, fake_dns, aioclient_mock, src
):
    fake_dns["cdn.example"] = "93.184.216.34"
    _mock_png(aioclient_mock, src)

    assert internal_fetch_url(hass, src) is None
    content_type, data = await fetch_image(hass, src)

    assert (content_type, data) == ("image/png", PNG)
    assert _requested(aioclient_mock) == [src]
    assert fake_dns["lookups"] == ["cdn.example"]


async def test_third_party_private_host_still_rejected(hass, internal_url, fake_dns):
    # The SSRF guard is untouched for anything that is not a self-hosted path.
    fake_dns["internal.local"] = "10.0.0.5"
    with pytest.raises(FetchRejectedError):
        await fetch_image(hass, "http://internal.local/secret.png")


@pytest.mark.parametrize(
    "src",
    [
        # Arbitrary internal host and port.
        f"http://10.0.0.5:22{PATH_AND_QUERY}",
        f"http://127.0.0.1:9000{PATH_AND_QUERY}",
        f"https://attacker.example:8443{PATH_AND_QUERY}",
        # Userinfo tricks that try to smuggle a different authority.
        f"http://ha.internal:8123@10.0.0.5:22{PATH_AND_QUERY}",
        f"http://user:pw@attacker.example{PATH_AND_QUERY}",
        # Path-only form.
        PATH_AND_QUERY,
    ],
)
async def test_ha_path_on_any_host_only_fetches_internal_base(
    hass, internal_url, fake_dns, aioclient_mock, src
):
    _mock_png(aioclient_mock, INTERNAL_URL)

    await fetch_image(hass, src)

    # Whatever host, port or userinfo the source named, none of it is used.
    assert _requested(aioclient_mock) == [INTERNAL_URL]
    assert fake_dns["lookups"] == []
    url, origin = internal_fetch_url(hass, src)
    assert url == INTERNAL_URL
    assert origin == INTERNAL_ORIGIN


@pytest.mark.parametrize(
    "src",
    [
        # Protocol-relative: a host with no scheme.
        f"//attacker.example{PATH_AND_QUERY}",
        f"ftp://attacker.example{PATH_AND_QUERY}",
        f"file://{PROXY_PATH}",
    ],
)
async def test_non_http_sources_not_routed_and_rejected(
    hass, internal_url, fake_dns, aioclient_mock, src
):
    assert internal_fetch_url(hass, src) is None
    with pytest.raises(FetchRejectedError):
        await fetch_image(hass, src)
    assert _requested(aioclient_mock) == []


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/api/media_player_proxy/media_player.main", True),
        ("/api/media_source_proxy/media-source://x/y.jpg", True),
        ("/api/camera_proxy/camera.front", True),
        ("/api/image_proxy/image.cover", True),
        # This integration's own endpoint: fetching it would recurse.
        ("/api/image_proxy/img/h:1a6cba3d", False),
        # Not image endpoints.
        ("/api/states", False),
        ("/api/media_player_proxy", False),
        ("/x/api/media_player_proxy/y", False),
        ("/auth/token", False),
        # Dot segments would be collapsed by the HTTP client and escape the
        # prefix, literally or percent-encoded.
        ("/api/media_player_proxy/../states", False),
        ("/api/media_player_proxy/%2e%2e/states", False),
        ("/api/media_player_proxy/%2E%2E%2Fstates", False),
        ("/api/media_player_proxy/./x", False),
        ("/api/media_player_proxy/..\\states", False),
    ],
)
def test_is_self_hosted_path(path, expected):
    assert is_self_hosted_path(path) is expected


async def test_dot_segment_path_is_not_routed_internally(
    hass, internal_url, fake_dns, aioclient_mock
):
    # Not treated as self-hosted, so it gets the ordinary guard on its own
    # host, which here is private and therefore rejected.
    src = "http://attacker.example/api/media_player_proxy/%2e%2e/states"
    fake_dns["attacker.example"] = "10.0.0.5"

    assert internal_fetch_url(hass, src) is None
    with pytest.raises(FetchRejectedError):
        await fetch_image(hass, src)
    assert _requested(aioclient_mock) == []


async def test_redirect_off_internal_origin_gets_full_guard(
    hass, internal_url, fake_dns, aioclient_mock
):
    fake_dns["internal.local"] = "10.0.0.5"
    aioclient_mock.get(
        INTERNAL_URL,
        status=302,
        headers={"Location": "http://internal.local/secret"},
    )
    with pytest.raises(FetchRejectedError):
        await fetch_image(hass, EXTERNAL_SRC)
    assert _requested(aioclient_mock) == [INTERNAL_URL]


@pytest.mark.parametrize(
    "location",
    [
        # Same host, different port.
        "http://ha.internal:22/api/media_player_proxy/x",
        # Same origin, but not an image endpoint.
        "/api/states",
    ],
)
async def test_redirect_within_internal_host_is_not_blanket_trusted(
    hass, internal_url, fake_dns, aioclient_mock, location
):
    fake_dns["ha.internal"] = "192.168.1.10"
    aioclient_mock.get(INTERNAL_URL, status=302, headers={"Location": location})
    with pytest.raises(FetchRejectedError):
        await fetch_image(hass, EXTERNAL_SRC)
    assert _requested(aioclient_mock) == [INTERNAL_URL]


async def test_third_party_redirect_to_internal_base_rejected(
    hass, internal_url, fake_dns, aioclient_mock
):
    # Only a registered source is routed internally. A third party cannot earn
    # the exemption by redirecting at Home Assistant's internal address.
    fake_dns["cdn.example"] = "93.184.216.34"
    fake_dns["ha.internal"] = "192.168.1.10"
    aioclient_mock.get(
        "https://cdn.example/art.png",
        status=302,
        headers={"Location": INTERNAL_URL},
    )
    with pytest.raises(FetchRejectedError):
        await fetch_image(hass, "https://cdn.example/art.png")
    assert _requested(aioclient_mock) == ["https://cdn.example/art.png"]


async def test_non_image_from_internal_base_still_fails(
    hass, internal_url, fake_dns, aioclient_mock
):
    aioclient_mock.get(
        INTERNAL_URL, content=b"{}", headers={"Content-Type": "application/json"}
    )
    with pytest.raises(FetchFailedError):
        await fetch_image(hass, EXTERNAL_SRC)


async def test_no_internal_url_falls_back_to_registered_source(
    hass, fake_dns, aioclient_mock
):
    # No internal_url and no HTTP server to detect a local address from: the
    # source is fetched as registered, under the full SSRF guard, as before.
    assert hass.config.internal_url is None
    assert internal_fetch_url(hass, EXTERNAL_SRC) is None

    fake_dns["ha.external.example"] = "93.184.216.34"
    _mock_png(aioclient_mock, EXTERNAL_SRC)

    content_type, _ = await fetch_image(hass, EXTERNAL_SRC)

    assert content_type == "image/png"
    assert _requested(aioclient_mock) == [EXTERNAL_SRC]
    assert fake_dns["lookups"] == ["ha.external.example"]


async def test_no_internal_url_keeps_private_host_rejected(hass, fake_dns):
    # The fallback grants nothing: a self-hosted path on a private host is
    # still refused when there is no internal base to route it to.
    fake_dns["ha.lan"] = "192.168.1.10"
    with pytest.raises(FetchRejectedError):
        await fetch_image(hass, f"http://ha.lan:8123{PATH_AND_QUERY}")


async def test_external_only_configuration_is_not_used(hass, fake_dns, aioclient_mock):
    # An external URL must never stand in for the internal base.
    hass.config.external_url = "https://ha.external.example"
    assert internal_fetch_url(hass, EXTERNAL_SRC) is None


async def test_view_serves_external_host_source_and_keeps_original_src(
    hass, internal_url, fake_dns, aioclient_mock, hass_client_no_auth
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, options={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    _mock_png(aioclient_mock, INTERNAL_URL)
    store = hass.data[DOMAIN][entry.entry_id]["store"]
    await store.async_register("h:1a6cba3d", EXTERNAL_SRC)

    client = await hass_client_no_auth()
    resp = await client.get("/api/image_proxy/img/h:1a6cba3d")

    assert resp.status == 200
    assert await resp.read() == PNG
    assert _requested(aioclient_mock) == [INTERNAL_URL]
    # The index still holds the source exactly as the card registered it.
    assert store.get("h:1a6cba3d")["src"] == EXTERNAL_SRC
