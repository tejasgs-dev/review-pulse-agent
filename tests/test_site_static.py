"""The static site's wiring to the backend: the API address in app.js must be allowed by every
page's Content-Security-Policy, or the browser blocks the live status (deployment-plan §7)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

SITE = Path(__file__).resolve().parent.parent / "site"
PAGES = ["index.html", "weeks.html", "how.html"]
APP_JS = (SITE / "assets" / "app.js").read_text(encoding="utf-8")


def api_base() -> str:
    m = re.search(r'const API_BASE = "([^"]+)";', APP_JS)
    assert m, "API_BASE not found in app.js"
    return m.group(1)


def csp(page: str) -> dict[str, list[str]]:
    html = (SITE / page).read_text(encoding="utf-8")
    m = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', html)
    assert m, f"{page} has no CSP"
    return {d.split()[0]: d.split()[1:] for d in m.group(1).split(";") if d.strip()}


def test_api_base_is_a_bare_https_origin():
    base = api_base()
    assert re.fullmatch(r"https://[a-z0-9.-]+", base), "no path and no trailing slash"


@pytest.mark.parametrize("page", PAGES)
def test_csp_allows_the_backend_and_nothing_else_remote(page):
    connect = csp(page)["connect-src"]
    assert connect == ["'self'", api_base()]


@pytest.mark.parametrize("page", PAGES)
def test_csp_stays_strict(page):
    policy = csp(page)
    assert policy["script-src"] == ["'self'"]
    assert policy["default-src"] == ["'self'"]
    assert policy["img-src"] == ["'self'", "data:"]


def test_browser_never_calls_the_mcp_server_directly():
    """The MCP check goes through the backend (/api/mcp-health); the page has no MCP address."""
    assert "gworkspace-mcp" not in APP_JS
    assert "/api/mcp-health" in APP_JS and "/api/status" in APP_JS


def test_no_polling():
    """Render's free hours are shared with the MCP server (§5): nothing may repeat by itself."""
    assert "setInterval" not in APP_JS


def test_mcp_failure_shows_needs_attention():
    assert '"Needs attention"' in APP_JS
    assert '"Offline"' not in APP_JS


def test_vercel_config_is_valid_and_keeps_pulses_fresh():
    cfg = json.loads((SITE / "vercel.json").read_text(encoding="utf-8"))
    rules = {r["source"]: {h["key"]: h["value"] for h in r["headers"]} for r in cfg["headers"]}
    assert "must-revalidate" in rules["/pulses/(.*)"]["Cache-Control"]
    assert "max-age=0" in rules["/pulses/(.*)"]["Cache-Control"]
