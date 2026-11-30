"""ReviewPulse backend API (Render, free plan). Read-only: every route is a GET.

It reads the same pulse JSON files the website serves (`site/pulses/`, from its own copy of
the repo), asks GitHub how the latest `pulse-check.yml` run went, and checks the MCP server's
`/healthz` when asked. It holds no LLM key and no MCP key, so it can't run, publish or email
the pulse. See docs/deployment-plan.md §2.

Kept separate from the `pulse` package on purpose: Render installs only
backend/requirements.txt, not the ML stack.

Run locally:  uvicorn app:app --app-dir backend --port 8001
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

WEEK_RE = re.compile(r"^\d{4}-W\d{2}$")
CACHE_SECONDS = 300           # GitHub and MCP answers are remembered for 5 minutes
FAILED_CACHE_SECONDS = 60     # ...but a failed GitHub call only for 1 minute
GITHUB_TIMEOUT_SECONDS = 10
MCP_TIMEOUT_SECONDS = 15

DEFAULT_PULSES_DIR = Path(__file__).resolve().parent.parent / "site" / "pulses"
DEFAULTS = {
    "GITHUB_REPO": "tejasgs-dev/review-pulse-agent",
    "GITHUB_WORKFLOW": "pulse-check.yml",
    "MCP_HEALTH_URL": "https://gworkspace-mcp.onrender.com/healthz",
}
RUNNING = {"queued", "in_progress", "waiting", "requested", "pending"}
FAILED = {"failure", "timed_out", "startup_failure", "action_required", "stale"}
NOT_RUN = {"cancelled", "skipped", "neutral"}


class TTLCache:
    """A tiny in-memory cache. Lost when the service sleeps or restarts, which is fine."""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._items: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        with self._lock:
            item = self._items.get(key)
            if item is None or item[0] <= self._clock():
                self._items.pop(key, None)
                return None
            return item[1]

    def put(self, key: str, value: Any, seconds: float) -> None:
        with self._lock:
            self._items[key] = (self._clock() + seconds, value)


def parse_origins(raw: str) -> list[str]:
    """`ALLOWED_ORIGINS`: comma-separated exact origins. A trailing `/` is forgiven."""
    return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]


def create_app(
    *,
    env: Mapping[str, str] | None = None,
    pulses_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    """Build the app. Tests pass a fake `env`, data folder, HTTP transport and clock."""
    env = os.environ if env is None else env
    pulses = Path(env.get("PULSES_DIR") or pulses_dir or DEFAULT_PULSES_DIR)
    repo = env.get("GITHUB_REPO") or DEFAULTS["GITHUB_REPO"]
    workflow = env.get("GITHUB_WORKFLOW") or DEFAULTS["GITHUB_WORKFLOW"]
    mcp_url = env.get("MCP_HEALTH_URL") or DEFAULTS["MCP_HEALTH_URL"]
    token = (env.get("GITHUB_TOKEN_READONLY") or "").strip()
    version = (env.get("RENDER_GIT_COMMIT") or "dev")[:7]
    cache = TTLCache(clock)

    app = FastAPI(title="ReviewPulse API", version=version,
                  description="Read-only data and status for the ReviewPulse website.")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=parse_origins(env.get("ALLOWED_ORIGINS", "")),
        allow_methods=["GET"],
        allow_headers=[],
        allow_credentials=False,
        max_age=600,
    )

    @app.middleware("http")
    async def no_store(request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def http_client(timeout: float) -> httpx.Client:
        return httpx.Client(timeout=timeout, transport=transport, follow_redirects=False,
                            headers={"User-Agent": "review-pulse-api"})

    # ------------------------------------------------------------------ pulse files
    def read_json(name: str) -> Any:
        try:
            return json.loads((pulses / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise HTTPException(404, "not found") from None
        except (OSError, ValueError):
            raise HTTPException(503, "pulse data unavailable") from None

    def latest_week() -> str | None:
        try:
            return read_json("index.json").get("latest")
        except HTTPException:
            return None

    # ------------------------------------------------------------------ GitHub
    def fetch_run() -> dict[str, Any]:
        cached = cache.get("run")
        if cached is not None:
            return cached
        url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/runs"
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            with http_client(GITHUB_TIMEOUT_SECONDS) as http:
                r = http.get(url, params={"per_page": 1}, headers=headers)
        except httpx.HTTPError:
            result = {"state": "unavailable", "reason": "github_unreachable"}
            cache.put("run", result, FAILED_CACHE_SECONDS)
            return result

        if r.status_code == 404:
            result = {"state": "none"}   # the workflow file doesn't exist (yet)
        elif r.status_code in (403, 429) and (
                r.headers.get("x-ratelimit-remaining") == "0" or r.status_code == 429):
            result = {"state": "unavailable", "reason": "github_rate_limit"}
        elif r.status_code != 200:
            result = {"state": "unavailable", "reason": f"github_http_{r.status_code}"}
        else:
            result = summarize_run(r)
        ok = result["state"] != "unavailable"
        cache.put("run", result, CACHE_SECONDS if ok else FAILED_CACHE_SECONDS)
        return result

    # ------------------------------------------------------------------ MCP health
    def check_mcp() -> dict[str, Any]:
        cached = cache.get("mcp")
        if cached is not None:
            return cached
        try:
            with http_client(MCP_TIMEOUT_SECONDS) as http:
                r = http.get(mcp_url)
        except httpx.TimeoutException:
            # A sleeping free Render service can take ~1 minute to answer. Not cached, so
            # the page can ask again.
            return {"state": "waking"}
        except httpx.HTTPError:
            result = {"state": "needs_attention", "reason": "unreachable"}
        else:
            if r.status_code in (502, 503, 504):
                return {"state": "waking"}   # Render's proxy while the instance starts
            try:
                healthy = r.status_code == 200 and r.json().get("status") == "ok"
            except (ValueError, AttributeError):
                healthy = False
            result = ({"state": "online"} if healthy else
                      {"state": "needs_attention", "reason": f"http_{r.status_code}"
                       if r.status_code != 200 else "unexpected_answer"})
        cache.put("mcp", result, CACHE_SECONDS)
        return result

    # ------------------------------------------------------------------ routes
    @app.get("/")
    def root() -> dict[str, Any]:
        return {"service": "review-pulse-api", "version": version,
                "endpoints": ["/healthz", "/api/pulses", "/api/pulses/latest",
                              "/api/pulses/{week}", "/api/status", "/api/mcp-health"]}

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/pulses")
    def pulses_index() -> Any:
        return read_json("index.json")

    @app.get("/api/pulses/latest")
    def pulses_latest() -> Any:
        week = latest_week()
        if not week or not WEEK_RE.fullmatch(week):
            raise HTTPException(404, "no pulse has been published yet")
        return read_json(f"{week}.json")

    @app.get("/api/pulses/{week}")
    def pulse_week(week: str) -> Any:
        if not WEEK_RE.fullmatch(week):
            raise HTTPException(400, "week must look like 2026-W46")
        return read_json(f"{week}.json")

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        return {
            "run": fetch_run(),
            "latest_week": latest_week(),
            "version": version,
            "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }

    @app.get("/api/mcp-health")
    def mcp_health() -> dict[str, Any]:
        return check_mcp()

    return app


def summarize_run(r: httpx.Response) -> dict[str, Any]:
    """Reduce GitHub's run list to the few fields the site shows."""
    try:
        runs = r.json().get("workflow_runs") or []
    except (ValueError, AttributeError):
        return {"state": "unavailable", "reason": "github_bad_answer"}
    if not runs:
        return {"state": "none"}
    run = runs[0]
    status, conclusion = run.get("status"), run.get("conclusion")
    if status in RUNNING:
        state = "running"
    elif conclusion == "success":
        state = "success"
    elif conclusion in NOT_RUN:
        state = "cancelled"
    elif conclusion in FAILED or status == "completed":
        state = "failure"
    else:
        state = "running"
    return {
        "state": state,
        "status": status,
        "conclusion": conclusion,
        "started_at": run.get("run_started_at") or run.get("created_at"),
        "updated_at": run.get("updated_at"),
        "event": run.get("event"),
        "url": run.get("html_url"),
    }


app = create_app()
