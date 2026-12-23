"""Step 15: the control plane serves the React admin UI and forwards agent calls."""

import httpx
import pytest
from fastapi.testclient import TestClient

from tomato.control_plane.app import create_app as create_control_plane


@pytest.fixture
def ui_dir(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html>admin ui</html>")
    (tmp_path / "assets" / "app.js").write_text("console.log('hi')")
    (tmp_path / "favicon.svg").write_text("<svg/>")
    (tmp_path.parent / "secret.txt").write_text("do not serve")
    return tmp_path


@pytest.fixture
def cp(settings, client, ui_dir):
    s = settings.model_copy(update={"admin_token": "test-admin", "admin_ui_dir": str(ui_dir)})
    with TestClient(create_control_plane(s)) as c:
        yield c


def test_ui_and_deep_links_get_index_html(cp):
    assert cp.get("/").text == "<html>admin ui</html>"
    assert cp.get("/teams/123").text == "<html>admin ui</html>"   # React router handles it after a refresh
    assert cp.get("/assets/app.js").text == "console.log('hi')"
    assert cp.get("/favicon.svg").text == "<svg/>"


def test_api_routes_still_win_and_unknown_api_is_json_404(cp):
    assert cp.get("/healthz").json()["service"] == "control-plane"
    assert cp.get("/api/meta", headers={"Authorization": "Bearer test-admin"}).status_code == 200
    missing = cp.get("/api/nope")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"


def test_files_outside_the_ui_folder_are_never_served(cp):
    assert "do not serve" not in cp.get("/../secret.txt").text
    assert "do not serve" not in cp.get("/%2e%2e/secret.txt").text


def test_no_ui_built_means_no_ui_routes(settings, client, tmp_path):
    s = settings.model_copy(update={"admin_ui_dir": str(tmp_path / "missing")})
    with TestClient(create_control_plane(s)) as c:
        assert c.get("/").status_code == 404


# ---------------------------------------------------------------- agent forwarding
def fake_agent(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/chat":
        return httpx.Response(200, json={"reply": "Refunded!", "echo": request.read().decode()})
    if request.url.path == "/orders":
        return httpx.Response(503, json={"detail": "Set AGENT_API_KEY"})
    return httpx.Response(200, json={"status": "reset"})


def test_agent_calls_are_forwarded_for_admins_only(cp):
    cp.app.state.agent_http = httpx.AsyncClient(base_url="http://agent", transport=httpx.MockTransport(fake_agent))
    admin = {"Authorization": "Bearer test-admin"}

    assert cp.post("/api/agent/chat", json={"message": "hi"}).status_code == 401
    reply = cp.post("/api/agent/chat", json={"message": "order 1042"}, headers=admin).json()
    assert reply["reply"] == "Refunded!" and "order 1042" in reply["echo"]

    error = cp.get("/api/agent/orders", headers=admin)     # agent's {"detail"} → our error shape
    assert error.status_code == 503 and error.json()["error"]["message"] == "Set AGENT_API_KEY"


def test_agent_down_is_a_clear_503(cp):
    def down(request):
        raise httpx.ConnectError("refused")
    cp.app.state.agent_http = httpx.AsyncClient(base_url="http://agent", transport=httpx.MockTransport(down))

    response = cp.post("/api/agent/reset", headers={"Authorization": "Bearer test-admin"})
    assert response.status_code == 503 and response.json()["error"]["code"] == "agent_unavailable"
