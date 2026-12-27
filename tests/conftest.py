import os
from pathlib import Path

import pytest

# Isolated test DB — env must be set before app modules import the engine.
# TWIGGY_TEST_DATABASE_URL overrides the sqlite file (used for the Postgres
# proof run); the file DB is deleted per session for a clean slate.
_OVERRIDE = os.environ.get("TWIGGY_TEST_DATABASE_URL")
TEST_DB = Path(__file__).parent / "test_twiggy.db"
if _OVERRIDE:
    os.environ["DATABASE_URL"] = _OVERRIDE
else:
    if TEST_DB.exists():
        TEST_DB.unlink()
    os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["JWT_SECRET"] = "test-secret-for-twiggy-genie-tests-0123456789"

from fastapi.testclient import TestClient  # noqa: E402

from twiggy.main import app  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def token(client):
    r = client.post("/api/eval/token", json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500})
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture()
def headers(token):
    return {"Authorization": f"Bearer {token}"}
