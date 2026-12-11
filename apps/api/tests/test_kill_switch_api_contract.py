from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("QUANTNIFTY_LEARNING_ROOT", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("QUANTNIFTY_DATABASE_URL", raising=False)
    monkeypatch.delenv("QUANTNIFTY_SQLITE_PATH", raising=False)
    from quantnifty import main
    main.live_paper.active = None
    return TestClient(main.app)


def test_kill_switch_post_requires_explicit_enabled_true(client):
    assert client.post("/api/v1/paper/kill-switch", json={}).status_code == 400
    assert client.post("/api/v1/paper/kill-switch", json={"enabled": False}).status_code == 400
    assert client.post("/api/v1/paper/kill-switch", json={"enabled": "true"}).status_code == 400
    # A rejected request must not have activated the halt.
    assert client.get("/api/v1/paper/kill-switch").json()["active"] is False


def test_kill_switch_activation_is_one_way_and_idempotent(client):
    first = client.post("/api/v1/paper/kill-switch", json={"enabled": True}).json()
    assert first["active"] is True and first["idempotent"] is False
    assert first["release_policy"] == "NEXT_TRADING_DAY_AUTOMATIC"
    second = client.post("/api/v1/paper/kill-switch", json={"enabled": True}).json()
    assert second["active"] is True and second["idempotent"] is True
    # There is no release: enabled=false is rejected and the halt stays on.
    assert client.post("/api/v1/paper/kill-switch", json={"enabled": False}).status_code == 400
    assert client.get("/api/v1/paper/kill-switch").json()["active"] is True


def test_kill_switch_has_a_single_route_owner():
    from quantnifty import main
    owners = [r for r in main.app.routes if getattr(r, "path", None) == "/api/v1/paper/kill-switch" and "POST" in (getattr(r, "methods", None) or set())]
    assert len(owners) == 1


def test_kill_switch_ui_only_sends_activation():
    source = (Path(__file__).parents[1] / "src" / "quantnifty" / "web" / "intelligence.html").read_text(encoding="utf-8")
    assert "body:JSON.stringify({enabled:true})" in source
    assert "RELEASE KILL SWITCH" not in source
    assert "RESETS NEXT TRADING DAY" in source
