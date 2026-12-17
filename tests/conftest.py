import os
import sys
import tempfile
from pathlib import Path

import pytest

TMP = tempfile.mkdtemp(prefix="pd_test_")
os.environ.update(DATA_DIR=TMP, WORKERS="0", RETRY_BASE_SECONDS="0", ALLOW_FAULT_INJECTION="1")
os.environ.pop("DEMO_PASSWORD", None)
os.environ.pop("GEMINI_API_KEY", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main, seed, worker  # noqa: E402

PW = "test-pass-123"


def drain():
    while worker.run_once():
        pass


@pytest.fixture(scope="session")
def client():
    with TestClient(main.app) as c:
        seed.seed(PW)
        drain()
        yield c


def login(c, email):
    r = c.post("/api/auth/login", json={"email": email, "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture(scope="session")
def ids(client):
    cl = {r["name"]: r["id"] for r in db.all_("SELECT id, name FROM clients")}
    docs = {r["filename"]: r["id"] for r in db.all_("SELECT id, filename FROM documents")}
    return {"clients": cl, "docs": docs}


@pytest.fixture(scope="session")
def h(client):
    return {k: login(client, e) for k, e in {
        "owner": "priya@banyanledger.test", "asha": "asha@banyanledger.test", "vikram": "vikram@banyanledger.test",
        "clientuser": "accounts@junipertransit.test", "kiran": "kiran@kestreltax.test"}.items()}
