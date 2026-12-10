"""Unauthenticated HTTP 307/302 Location header analyzer for permanent mall_id resolution."""

from __future__ import annotations

import re
import urllib.error
import urllib.request


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def extract_mall_id_from_location(location_url: str) -> str | None:
    m = re.search(r"mall_id=(\d+)", location_url or "")
    return m.group(1) if m else None


def resolve_shortlink_to_mall_id(short_url: str, timeout: float = 10.0) -> tuple[str | None, str]:
    """Inspect HTTP 307/302 Location header without cookies/login to extract permanent numeric mall_id."""
    opener = urllib.request.build_opener(_NoRedirectHandler)
    req = urllib.request.Request(short_url, headers={"User-Agent": "Mozilla/5.0"})
    location = ""
    try:
        resp = opener.open(req, timeout=timeout)
        location = resp.headers.get("Location") or resp.geturl() or ""
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location") or ""
    return extract_mall_id_from_location(location), location
