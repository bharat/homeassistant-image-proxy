"""
Route Home Assistant's own image endpoints to its internal base URL.

A card registers art sources as the browser sees them. When that art is served
by Home Assistant itself (a media player's browse thumbnail, a camera or image
entity snapshot), the source carries the browser's origin. If the frontend was
opened through an external hostname behind an authenticating reverse proxy
(Cloudflare Access, Authelia, oauth2-proxy and so on), a server-side fetch of
that URL has no proxy session and gets the proxy's HTML login page instead of
the image.

So a source whose *path* is one of Home Assistant's own image endpoints is
fetched from Home Assistant's internal base URL instead. Matching is on the path
alone, whatever the host: the set of hostnames a frontend can be reached through
is not knowable from the server (the configuration holds one internal and one
external URL, and the failing case is typically a second external hostname), so
matching on known hosts would miss exactly the case this exists for.

That is safe because the source's scheme, host, port and userinfo are discarded
outright. Only the path and query survive, and they are appended to a base that
comes from Home Assistant's own configuration, never from the registered URL. A
source can therefore not steer the fetch at another host or port. The endpoints
reached are token-protected ones the registering (authenticated) client could
already read directly; the server sends no credentials of its own.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, unquote, urlsplit

from homeassistant.helpers.network import NoURLAvailableError, get_url

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Home Assistant endpoints that serve images and authorise by a ``token`` query
# parameter rather than by the caller's session.
_SELF_HOSTED_PREFIXES = (
    "/api/media_player_proxy/",
    "/api/media_source_proxy/",
    "/api/camera_proxy/",
    # Core image entities: /api/image_proxy/<entity_id>.
    "/api/image_proxy/",
)

# This integration's own serving endpoint shares the core image prefix. It must
# never be a fetch target: a key whose source is its own img URL would recurse.
_OWN_ENDPOINT_PREFIX = "/api/image_proxy/img/"

_DEFAULT_PORTS = {"http": 80, "https": 443}

type Origin = tuple[str, str, int]


def is_self_hosted_path(path: str) -> bool:
    """
    Return True if path is one of Home Assistant's own image endpoints.

    A path with a dot segment or a backslash is refused. The HTTP client decodes
    ``%2e`` and collapses ``..`` before sending, so such a path could leave the
    matched prefix after the check; it is treated as an ordinary source instead.
    """
    if not path.startswith(_SELF_HOSTED_PREFIXES):
        return False
    if path.startswith(_OWN_ENDPOINT_PREFIX):
        return False
    decoded = unquote(path)
    if "\\" in decoded:
        return False
    return not any(segment in (".", "..") for segment in decoded.split("/"))


def _origin(parts: SplitResult) -> Origin | None:
    """Return ``(scheme, host, port)`` for a split URL, or None if unusable."""
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    return scheme, host.lower(), port or _DEFAULT_PORTS[scheme]


def _internal_base(hass: HomeAssistant) -> SplitResult | None:
    """Return Home Assistant's internal base URL, split, or None if unknown."""
    try:
        base = get_url(
            hass, allow_external=False, allow_cloud=False, prefer_external=False
        )
    except NoURLAvailableError:
        return None
    parts = urlsplit(base)
    if _origin(parts) is None:
        return None
    return parts


def internal_fetch_url(hass: HomeAssistant, src: str) -> tuple[str, Origin] | None:
    """
    Return the internal URL to fetch for a self-hosted source, with its origin.

    Returns None when ``src`` is not one of Home Assistant's own image endpoints,
    or when no internal base URL can be determined. The caller then fetches
    ``src`` as registered, under the full SSRF guard, exactly as before.

    ``src`` may be absolute (any http or https host) or path-only. Its path and
    query are kept byte for byte; nothing else of it is used.
    """
    parts = urlsplit(src)
    if parts.scheme or parts.netloc:
        if _origin(parts) is None:
            return None
    elif not src.startswith("/"):
        return None
    if not is_self_hosted_path(parts.path):
        return None

    base = _internal_base(hass)
    if base is None:
        _LOGGER.debug(
            "No internal URL available; fetching self-hosted source %s as registered",
            src,
        )
        return None
    origin = _origin(base)
    if origin is None:
        return None

    url = f"{base.scheme}://{base.netloc}{parts.path}"
    if parts.query:
        url = f"{url}?{parts.query}"
    return url, origin


def is_trusted_internal_url(url: str, origin: Origin) -> bool:
    """
    Return True if url is a self-hosted image endpoint on the given origin.

    Used per hop, so a redirect that leaves Home Assistant's internal origin, or
    its image endpoints, falls back to the full SSRF guard.
    """
    parts = urlsplit(url)
    return _origin(parts) == origin and is_self_hosted_path(parts.path)
