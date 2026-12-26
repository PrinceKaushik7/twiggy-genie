"""Test fixtures: one real uvicorn server (temp DB, fast simulator, rules agent) shared by
all tests, so REST, the MCP client and the SSE chat are exercised exactly as in production."""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="twiggy-tests-")
os.environ.update({
    "DB_PATH": f"{TMP}/test.db",
    "AGENT_MODE": "rules",
    "SIM_SECONDS_PER_MIN": "0.05",     # a 40-minute order finishes in ~2 seconds
    "CONFIRMATION_TTL_SECONDS": "4",
    "EVAL_TOKEN_RATE_PER_MIN": "100000",
})


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def base_url():
    import uvicorn
    from app.main import app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{url}/api/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        raise RuntimeError("test server did not start")
    yield url
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture()
def http(base_url):
    with httpx.Client(base_url=base_url, timeout=30) as c:
        yield c


def make_user(http, **profile) -> dict:
    body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", **profile}
    r = http.post("/api/eval/token", json=body)
    assert r.status_code == 200, r.text
    tok = r.json()["token"]
    return {"token": tok, "h": {"Authorization": f"Bearer {tok}"}}


@pytest.fixture()
def user(http):
    return make_user(http)


@pytest.fixture()
def veg_peanut(http):
    return make_user(http, diet="veg", allergens=["peanut"], city="Bengaluru", budget=500)
