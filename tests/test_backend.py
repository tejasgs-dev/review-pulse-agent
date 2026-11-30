"""The Render backend (backend/app.py): read-only routes, CORS, GitHub run status, MCP health.

No network: GitHub and the MCP server are faked with httpx.MockTransport.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend" / "app.py"
SITE_ORIGIN = "https://review-pulse.vercel.app"

_spec = importlib.util.spec_from_file_location("reviewpulse_backend", BACKEND)
backend = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backend)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeWeb:
    """Answers GitHub's runs API and the MCP /healthz; counts the calls."""

    def __init__(self):
        self.github: httpx.Response | Exception = httpx.Response(200, json={
            "total_count": 1, "workflow_runs": [run_json()]})
        self.mcp: httpx.Response | Exception = httpx.Response(200, json={"status": "ok"})
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        answer = self.mcp if request.url.host == "mcp.test" else self.github
        if isinstance(answer, Exception):
            raise answer
        return answer

    def hosts(self) -> list[str]:
        return [c.url.host for c in self.calls]


def run_json(**over) -> dict:
    run = {"status": "completed", "conclusion": "success", "event": "schedule",
           "run_started_at": "2026-11-23T03:34:00Z", "created_at": "2026-11-23T03:33:00Z",
           "updated_at": "2026-11-23T03:39:00Z",
           "html_url": "https://github.com/tejasgs-dev/review-pulse-agent/actions/runs/1",
           "head_sha": "abc", "actor": {"login": "someone"}}
    run.update(over)
    return run


@pytest.fixture
def pulses(tmp_path: Path) -> Path:
    """A copy of the real committed site data, so tests can change it."""
    dst = tmp_path / "pulses"
    shutil.copytree(ROOT / "site" / "pulses", dst)
    return dst


@pytest.fixture
def web() -> FakeWeb:
    return FakeWeb()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def make_client(pulses: Path, web: FakeWeb, clock: FakeClock, **env) -> TestClient:
    base = {"ALLOWED_ORIGINS": SITE_ORIGIN, "MCP_HEALTH_URL": "https://mcp.test/healthz"}
    base.update(env)
    app = backend.create_app(env=base, pulses_dir=pulses, transport=httpx.MockTransport(web),
                             clock=clock)
    return TestClient(app)


@pytest.fixture
def client(pulses, web, clock) -> TestClient:
    return make_client(pulses, web, clock)


# ---------------------------------------------------------------- basic routes
def test_healthz_makes_no_outside_calls(client, web):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert web.calls == []


def test_pulse_routes_serve_the_committed_files(client, pulses):
    index = json.loads((pulses / "index.json").read_text(encoding="utf-8"))
    assert client.get("/api/pulses").json() == index
    latest = client.get("/api/pulses/latest").json()
    assert latest["week"] == index["latest"]
    oldest = index["weeks"][-1]["week"]
    assert client.get(f"/api/pulses/{oldest}").json()["week"] == oldest


@pytest.mark.parametrize("week", ["nope", "2026-W4", "2026-w46", "2026-W46.json", "index"])
def test_bad_week_names_are_400(client, week):
    assert client.get(f"/api/pulses/{week}").status_code == 400


@pytest.mark.parametrize("path", ["/api/pulses/..%2Findex", "/api/pulses/..%2F..%2Fpyproject",
                                  "/api/pulses/%2e%2e/index"])
def test_paths_outside_the_data_folder_are_refused(client, path):
    r = client.get(path)
    assert r.status_code in (400, 404)
    assert "weeks" not in r.text and "build-system" not in r.text


def test_unknown_week_is_404(client):
    assert client.get("/api/pulses/1999-W01").status_code == 404


def test_missing_data_is_an_error_not_a_crash(tmp_path, web, clock):
    c = make_client(tmp_path / "empty", web, clock)
    assert c.get("/api/pulses").status_code == 404
    assert c.get("/api/pulses/latest").status_code == 404
    assert c.get("/api/status").json()["latest_week"] is None


def test_only_get_is_allowed(client):
    assert client.post("/api/pulses").status_code == 405
    assert client.delete("/api/status").status_code == 405


def test_responses_are_not_cached_by_browsers(client):
    assert client.get("/api/status").headers["cache-control"] == "no-store"


def test_default_data_folder_is_the_sites():
    assert backend.DEFAULT_PULSES_DIR == ROOT / "site" / "pulses"
    assert (backend.DEFAULT_PULSES_DIR / "index.json").is_file()


# ---------------------------------------------------------------- CORS
def test_cors_allows_only_the_configured_origin(client):
    ok = client.get("/api/status", headers={"Origin": SITE_ORIGIN})
    assert ok.headers["access-control-allow-origin"] == SITE_ORIGIN
    other = client.get("/api/status", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in other.headers
    preview = client.get("/api/status",
                         headers={"Origin": "https://review-pulse-git-x-me.vercel.app"})
    assert "access-control-allow-origin" not in preview.headers


def test_cors_preflight_allows_get_only(client):
    r = client.options("/api/status", headers={"Origin": SITE_ORIGIN,
                                               "Access-Control-Request-Method": "GET"})
    assert r.status_code == 200
    bad = client.options("/api/status", headers={"Origin": SITE_ORIGIN,
                                                  "Access-Control-Request-Method": "POST"})
    assert bad.status_code == 400


def test_allowed_origins_parsing():
    assert backend.parse_origins(" https://a.app/ ,https://b.app,, ") == [
        "https://a.app", "https://b.app"]
    assert backend.parse_origins("") == []


def test_no_allowed_origins_means_no_browser_access(pulses, web, clock):
    c = make_client(pulses, web, clock, ALLOWED_ORIGINS="")
    r = c.get("/api/status", headers={"Origin": SITE_ORIGIN})
    assert r.status_code == 200 and "access-control-allow-origin" not in r.headers


# ---------------------------------------------------------------- /api/status
def test_status_reports_the_latest_run(client, web, pulses):
    body = client.get("/api/status").json()
    run = body["run"]
    assert run["state"] == "success"
    assert run["started_at"] == "2026-11-23T03:34:00Z"
    assert run["url"].endswith("/actions/runs/1")
    assert "actor" not in run and "head_sha" not in run
    index = json.loads((pulses / "index.json").read_text(encoding="utf-8"))
    assert body["latest_week"] == index["latest"]
    req = web.calls[0]
    assert req.url.path == ("/repos/tejasgs-dev/review-pulse-agent/actions/workflows/"
                            "pulse-check.yml/runs")
    assert req.url.params["per_page"] == "1"
    assert "authorization" not in req.headers


def test_status_uses_the_read_only_token_when_set(pulses, web, clock):
    c = make_client(pulses, web, clock, GITHUB_TOKEN_READONLY="tok_123")
    c.get("/api/status")
    assert web.calls[0].headers["authorization"] == "Bearer tok_123"


def test_status_never_returns_the_token(pulses, web, clock):
    c = make_client(pulses, web, clock, GITHUB_TOKEN_READONLY="tok_secret_123")
    assert "tok_secret_123" not in c.get("/api/status").text
    web.github = httpx.Response(401, json={"message": "Bad credentials"})
    clock.now += 400
    assert "tok_secret_123" not in c.get("/api/status").text


@pytest.mark.parametrize(("status", "conclusion", "state"), [
    ("completed", "success", "success"),
    ("completed", "failure", "failure"),
    ("completed", "timed_out", "failure"),
    ("completed", "startup_failure", "failure"),
    ("completed", "cancelled", "cancelled"),
    ("in_progress", None, "running"),
    ("queued", None, "running"),
])
def test_run_states(client, web, status, conclusion, state):
    web.github = httpx.Response(200, json={"workflow_runs": [
        run_json(status=status, conclusion=conclusion)]})
    assert client.get("/api/status").json()["run"]["state"] == state


def test_never_run_and_missing_workflow_mean_not_set_up(pulses, web, clock):
    web.github = httpx.Response(200, json={"total_count": 0, "workflow_runs": []})
    assert make_client(pulses, web, clock).get("/api/status").json()["run"] == {"state": "none"}
    web.github = httpx.Response(404, json={"message": "Not Found"})
    assert make_client(pulses, web, clock).get("/api/status").json()["run"] == {"state": "none"}


def test_rate_limit_is_reported_calmly(client, web):
    web.github = httpx.Response(403, headers={"x-ratelimit-remaining": "0"},
                                json={"message": "API rate limit exceeded"})
    r = client.get("/api/status")
    assert r.status_code == 200
    assert r.json()["run"] == {"state": "unavailable", "reason": "github_rate_limit"}


def test_github_down_is_reported_calmly(client, web):
    web.github = httpx.ConnectError("boom")
    r = client.get("/api/status")
    assert r.status_code == 200 and r.json()["run"]["state"] == "unavailable"
    assert r.json()["latest_week"]


def test_github_answer_is_cached_for_five_minutes(client, web, clock):
    client.get("/api/status")
    client.get("/api/status")
    assert web.hosts() == ["api.github.com"]
    clock.now += 299
    client.get("/api/status")
    assert len(web.calls) == 1
    clock.now += 2
    client.get("/api/status")
    assert len(web.calls) == 2


def test_github_failure_is_retried_after_a_minute(client, web, clock):
    web.github = httpx.Response(500)
    client.get("/api/status")
    clock.now += 30
    client.get("/api/status")
    assert len(web.calls) == 1
    clock.now += 31
    web.github = httpx.Response(200, json={"workflow_runs": [run_json()]})
    assert client.get("/api/status").json()["run"]["state"] == "success"


def test_status_does_not_touch_the_mcp_server(client, web):
    client.get("/api/status")
    assert "mcp.test" not in web.hosts()


def test_version_comes_from_render(pulses, web, clock):
    c = make_client(pulses, web, clock, RENDER_GIT_COMMIT="0123456789abcdef")
    assert c.get("/api/status").json()["version"] == "0123456"
    assert make_client(pulses, web, clock).get("/api/status").json()["version"] == "dev"


# ---------------------------------------------------------------- /api/mcp-health
def test_mcp_online(client, web):
    assert client.get("/api/mcp-health").json() == {"state": "online"}
    assert web.hosts() == ["mcp.test"]


@pytest.mark.parametrize("answer", [
    httpx.Response(500, text="Internal Server Error"),
    httpx.Response(401, json={"detail": "unauthorized"}),
    httpx.Response(200, json={"status": "degraded"}),
    httpx.Response(200, text="<html>not json</html>"),
    httpx.Response(200, json=["ok"]),
    httpx.ConnectError("refused"),
])
def test_mcp_problems_mean_needs_attention_not_a_crash(client, web, answer):
    web.mcp = answer
    r = client.get("/api/mcp-health")
    assert r.status_code == 200
    assert r.json()["state"] == "needs_attention"


@pytest.mark.parametrize("answer", [
    httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow"), httpx.Response(503)])
def test_mcp_waking_is_not_cached(client, web, answer):
    web.mcp = answer
    assert client.get("/api/mcp-health").json() == {"state": "waking"}
    web.mcp = httpx.Response(200, json={"status": "ok"})
    assert client.get("/api/mcp-health").json() == {"state": "online"}
    assert len(web.calls) == 2


def test_mcp_answer_is_cached_for_five_minutes(client, web, clock):
    client.get("/api/mcp-health")
    client.get("/api/mcp-health")
    assert len(web.calls) == 1
    clock.now += 301
    client.get("/api/mcp-health")
    assert len(web.calls) == 2


def test_mcp_failure_does_not_break_anything_else(client, web):
    web.mcp = httpx.ConnectError("down")
    assert client.get("/api/mcp-health").json()["state"] == "needs_attention"
    assert client.get("/api/status").json()["run"]["state"] == "success"
    assert client.get("/api/pulses/latest").status_code == 200
    assert client.get("/healthz").json() == {"status": "ok"}


def test_mcp_check_sends_no_key(pulses, web, clock):
    c = make_client(pulses, web, clock, PULSE_MCP_API_KEY="should-not-be-used")
    c.get("/api/mcp-health")
    req = web.calls[0]
    assert req.method == "GET"
    assert "authorization" not in req.headers and "x-api-key" not in req.headers


# ---------------------------------------------------------------- packaging
def test_backend_stays_light():
    """Render installs only backend/requirements.txt: the app mustn't import the pulse package
    or anything heavy, and every requirement is pinned."""
    source = BACKEND.read_text(encoding="utf-8")
    for heavy in ("import pulse", "from pulse", "sklearn", "pandas", "model2vec", "groq",
                  "anthropic", "import mcp", "from mcp"):
        assert heavy not in source
    reqs = [line for line in (ROOT / "backend" / "requirements.txt").read_text().splitlines()
            if line.strip() and not line.startswith("#")]
    assert {r.split("==")[0] for r in reqs} == {"fastapi", "uvicorn", "httpx"}
    assert all("==" in r for r in reqs)
