import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="logistic-test-")
os.environ.setdefault("ATI_TOKEN", "test")
os.environ.setdefault("TELEPHONY", "mock")
os.environ["TZ"] = "Europe/Moscow"
import time
time.tzset()

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def make_client():
    import auth
    import main

    def make(role="owner", login=None):
        login = login or f"{role}1"
        if not main.q("select 1 from users where login=?", login):
            auth.create_user(main.DB, login, "password123", role)
        c = TestClient(main.app)
        assert c.post("/api/login", json={"login": login, "password": "password123"}).status_code == 200
        return c
    yield make
    auth.FAILS.clear()
    for t in ("users", "sessions", "actions"):
        main.DB.execute(f"delete from {t}")
