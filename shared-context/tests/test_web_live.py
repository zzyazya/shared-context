import hashlib
import json
import threading
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from helpers import make_project, start_broker, stop_server, write_runtime_config
from shared_context.contracts.models import ContextEvent
from shared_context.plugin.extraction.engine import ProjectContextAssetExtractionEngine
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


@pytest.fixture
def live_stack(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "web"))
    import broker
    import live

    central = start_broker(tmp_path / "team")
    address = f"http://127.0.0.1:{central.server_port}"
    web = live.make_server({"central": {"url": address, "token": "broker-token"}}, port=0)
    threading.Thread(target=web.serve_forever, daemon=True).start()

    def endpoint(user):
        root = tmp_path / user
        write_runtime_config(root, address)
        sidecar = LocalSidecar(root)
        identity = sidecar.state.register_identity(user, team_id="team-a")
        sidecar.refresh_identity_binding()
        assert sidecar._register_owner_endpoint(identity)["status"] == "ok"
        return sidecar

    def request(path, cookie="", body=None):
        connection = HTTPConnection("127.0.0.1", web.server_port, timeout=15)
        try:
            connection.request("GET" if body is None else "POST", path,
                               None if body is None else json.dumps(body),
                               {"X-Workspace-Request": "1", "Cookie": cookie})
            response = connection.getresponse()
            payload = response.read()
            if response.headers.get_content_type() == "application/json":
                payload = json.loads(payload)
            return response.status, response.headers, payload
        finally:
            connection.close()

    def login(user):
        code = broker.issue_code(tmp_path / user)
        status, headers, payload = request("/api/live/login", body={"code": code})
        assert status == 200 and payload == {"status": "ok"}
        assert "HttpOnly" in headers["Set-Cookie"] and "SameSite=Strict" in headers["Set-Cookie"]
        assert request("/api/live/login", body={"code": code})[0] == 401
        return headers["Set-Cookie"].split(";")[0]

    try:
        yield central, web, endpoint, request, login
    finally:
        stop_server(web)
        stop_server(central)


def test_authenticated_read_only_site(live_stack):
    import broker

    central, web, endpoint, request, login = live_stack
    reader = endpoint("gz1001")
    assert request("/api/live")[0] == 401
    assert request("/api/live/inbox")[0] == 401
    assert b'data-live="true"' in request("/")[2]
    cookie = login("gz1001")
    assert request("/api/live", cookie)[2]["projects"] == []
    assert request("/api/demo", cookie)[0] == 404
    assert request("/api/live", cookie, {"user_id": "gz1002"})[0] == 404
    session = next(iter(web.sessions.values()))
    with pytest.raises(broker.Unavailable):
        session.call("/projects/upsert", {})
    with pytest.raises(broker.Unavailable):
        session.call("/web/issue-code", {})
    assert request("/api/live/logout", cookie, {})[0] == 200
    assert request("/api/live", cookie)[0] == 401
    with pytest.raises(broker.LoginRequired):
        session.call("/projects/list", {})
    cookie = login("gz1001")
    registry = central.governance_control_plane.endpoint_credentials
    registry.set_status(registry.principal_for_registered_endpoint(reader.team.endpoint_id), "revoked")
    assert request("/api/live", cookie)[0] == 401


def test_handoff_access(live_stack, tmp_path):
    _, _, endpoint, request, login = live_stack
    sender = endpoint("gz1001")
    endpoint("gz1002")
    endpoint("gz1003")
    created = sender.team.ensure_workspace_project(
        workspace_id="sample-ws", display_name="Sample Project", aliases=[], repo_fingerprints=[]
    )
    assert created["status"] == "ok", created
    image = b"\x89PNG\r\n\x1a\nsample"
    digest = hashlib.sha256(image).hexdigest()
    (tmp_path / digest).write_bytes(image)
    snapshot = {
        "handoff_id": "test-handoff", "intent_id": "test-intent", "intent_revision": 1,
        "workspace_id": "sample-ws", "recipients": [{"kind": "user", "ref": "gz1002"}],
        "intent": {"intent_type": "bug_diagnosis", "title": "复测", "problem": "显示异常",
                   "goal": "显示正常", "next_action": "复测并记录",
                   "media": [{"file_name": "image.png", "size_bytes": len(image), "media_id": digest}]},
    }
    assert sender.team.submit_work_handoff_media(snapshot, tmp_path)["status"] == "ok"
    recipient = login("gz1002")
    other = login("gz1003")
    data = request("/api/live", recipient)[2]
    assert "token" not in json.dumps(data) and "exact_selector" not in json.dumps(data)
    pid = data["current"]["id"]
    assert request("/api/live/inbox", recipient)[2]["projects"][pid][0]["id"] == "test-handoff"
    assert request("/api/live/inbox", other)[2]["projects"][pid] == []
    route = f"/api/live/handoff/{pid}/test-handoff"
    source = request(route, recipient)[2]
    assert ["问题", "显示异常"] in source["sections"]
    media = source["materials"][0]["url"]
    assert request(media, recipient)[2] == image
    assert request(route, other)[0] != 200
    assert request(media, other)[0] != 200
    assert request(media)[0] == 401


def test_member_web_login(live_stack, tmp_path):
    import broker

    _, web, endpoint, request, _ = live_stack
    endpoint("gz1001")
    site = urlsplit(f"http://127.0.0.1:{web.server_port}")
    code = broker.issue_code(tmp_path / "gz1001", site)
    status, headers, _ = request("/api/live/login", body={"code": code})
    assert status == 200
    cookie = headers["Set-Cookie"].split(";")[0]
    assert request("/api/live", cookie)[2]["viewer"] == "gz1001"
    assert request("/api/live/login", body={"code": code})[0] == 401
    code = broker.issue_code(tmp_path / "gz1001", site)
    assert request("/api/live/login", body={"code": code + "f"})[0] == 401
    assert request("/api/live/login", body={"code": code})[0] == 401
    next(iter(web.sessions.values())).expires = 0
    assert request("/api/live", cookie)[0] == 401


def test_registration_password_login_and_revocation(live_stack):
    central, _, endpoint, request, login = live_stack
    owner = endpoint("gz10001")
    endpoint("gz1002")
    cookie = login("gz10001")
    user = {"user_id": "GZ10001", "password": "team workspace sample"}
    registration = {**user, "confirm_password": user["password"]}
    assert request("/api/live/register", body=registration)[0] == 401
    assert request("/api/live/register", cookie, {**registration, "user_id": "gz1002"})[0] == 403
    assert request("/api/live/register", cookie, {**registration, "user_id": "gz123"})[0] == 400
    assert request("/api/live/register", cookie, {**registration, "confirm_password": "does not match"})[0] == 400
    assert request("/api/live/register", cookie, {**registration, "password": "short"})[0] == 400
    assert request("/api/live", cookie)[2]["registered"] is False
    assert request("/api/live/register", cookie, registration)[0] == 200
    assert request("/api/live", cookie)[2]["registered"] is True
    replacement = {**registration, "password": "different sample", "confirm_password": "different sample"}
    assert request("/api/live/register", cookie, replacement)[0] == 409
    assert request("/api/live/logout", cookie, {})[0] == 200
    assert request("/api/live/login", body={**user, "password": "incorrect password"})[0] == 401
    assert request("/api/live/login", body={**user, "user_id": "gz1002"})[0] == 401
    status, headers, payload = request("/api/live/login", body=user)
    assert status == 200 and payload == {"status": "ok"}
    new_cookie = headers["Set-Cookie"].split(";")[0]
    assert new_cookie != cookie
    assert request("/api/live", new_cookie)[2]["viewer"] == "gz10001"
    registry = central.governance_control_plane.endpoint_credentials
    assert user["password"].encode() not in (registry.paths.team_root / "web-accounts.sqlite3").read_bytes()
    registry.set_status(registry.principal_for_registered_endpoint(owner.team.endpoint_id), "revoked")
    assert request("/api/live", new_cookie)[0] == 401
    assert request("/api/live/login", body=user)[0] == 401


def test_registration_by_code(live_stack, tmp_path):
    import broker

    _, _, endpoint, request, _ = live_stack
    endpoint("gz1002")
    member_home = tmp_path / "gz1002"
    registration = {"user_id": "gz1001", "password": "member sample 13", "confirm_password": "member sample 13"}
    registration["code"] = broker.issue_code(member_home)
    status, headers, _ = request("/api/live/register", body=registration)
    assert status == 403 and "Set-Cookie" not in headers
    registration["user_id"] = "gz1002"
    registration["code"] = broker.issue_code(member_home)
    status, headers, _ = request("/api/live/register", body=registration)
    assert status == 200
    cookie = headers["Set-Cookie"].split(";")[0]
    data = request("/api/live", cookie)[2]
    assert data["registered"] and data["viewer"] == "gz1002"
    assert request("/api/live/register", body=registration)[0] == 401


def test_password_limit_and_persistence(live_stack):
    from shared_context.central.web_access import WebAccess

    central, _, endpoint, request, login = live_stack
    endpoint("gz1001")
    user = {"user_id": "gz1001", "password": "test password 19"}
    assert request("/api/live/register", login("gz1001"), {**user, "confirm_password": user["password"]})[0] == 200
    fresh = WebAccess(central.governance_control_plane.endpoint_credentials, None)
    assert fresh.password_login(**user)["user_id"] == "gz1001"
    for _ in range(6):
        assert request("/api/live/login", body={**user, "password": "wrong password"})[0] == 401
    assert request("/api/live/login", body=user)[0] == 429


def test_trial_password_box(monkeypatch):
    import base64
    pytest.importorskip("nacl")
    from nacl.public import Box, PrivateKey, PublicKey

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "web"))
    from broker import LoginRequired
    from trial_box import TrialBox

    if not (Path(__file__).parents[1] / "web/node_modules/tweetnacl/nacl-fast.min.js").is_file():
        pytest.skip("Optional trial browser package not installed")
    trial = TrialBox()
    route = "/api/live/login"
    address = "127.0.0.1"
    envelope = trial.issue(address)
    client = PrivateKey.generate()
    box = Box(client, PublicKey(base64.b64decode(envelope["public_key"])))
    body = json.dumps({"password": "login sample 01", "path": route}).encode()
    envelope["public_key"] = base64.b64encode(bytes(client.public_key))
    envelope["ciphertext"] = base64.b64encode(box.encrypt(body, base64.b64decode(envelope["nonce"])).ciphertext)
    assert trial.open(address, route, envelope) == {"password": "login sample 01"}
    with pytest.raises(LoginRequired):
        trial.open(address, route, envelope)
    with pytest.raises(LoginRequired):
        trial.open(address, route, {"password": "plaintext"})


def test_web_code_expiry(monkeypatch):
    from shared_context.central import web_access
    from shared_context.contracts.governance import AuthenticatedPrincipal

    current = 100
    monkeypatch.setattr(web_access, "time", type("Clock", (), {"monotonic": lambda: current}))
    access = web_access.WebAccess(None, None)
    token = access.issue(AuthenticatedPrincipal(user_id="gz1001", endpoint_id="member", team_id="a"))
    current += token["expires_in"]
    with pytest.raises(PermissionError):
        access.exchange(token["code"])


def test_source_paging_fails_closed(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "web"))
    import broker

    selector = {"resource_id": "test", "content_digest": "sha256:sample"}
    def read(route, payload):
        assert route == "/read-through-slice" and payload["exact_selector"] == selector
        return {"status": "readable_now", "loaded_mode": "full_text", "content_hash": "sha256:sample",
                "content": str(payload["start_line"]), "next_start_line": 2, "at_source_end": payload["start_line"] == 2}

    reference = ("generic", selector, {})
    assert broker.source_content(read, reference) == "1\n2"
    for override in ({"status": "owner_offline"}, {"loaded_mode": "summary_snapshot"},
                     {"content_hash": "sha256:new"}, {"next_start_line": 1}):
        with pytest.raises(broker.Unavailable):
            broker.source_content(lambda route, payload: {**read(route, payload), **override}, reference)


def test_live_source(live_stack, tmp_path, monkeypatch):
    from test_scope_artifact_http_integration import deterministic_hints, sync_until_bound

    central, _, _, request, login = live_stack
    central.maintenance_stop_event.set()
    monkeypatch.setattr("shared_context.plugin.extraction.materials.build_local_extraction_hints",
                        deterministic_hints)
    home = tmp_path / "gz1001"
    owner_http = make_sidecar_server("127.0.0.1", 0, home, tmp_path / "owner", token="owner-test-token")
    owner_http.maintenance_stop_event.set()
    threading.Thread(target=owner_http.serve_forever, daemon=True).start()
    try:
        write_runtime_config(home, f"http://127.0.0.1:{central.server_port}",
                             owner_url=f"http://127.0.0.1:{owner_http.server_port}", owner_token="owner-test-token")
        project = make_project(tmp_path, "sample")
        owner = LocalSidecar(home, tmp_path / "owner")
        identity = owner.state.register_identity("gz1001", team_id="team-a")
        workspace = owner.state.enable_workspace(project, workspace_id="shared-workspace")
        assert owner._register_owner_endpoint(identity)["status"] == "ok"
        assert owner.create_public_project_view(
            str(project), project_id="project-alpha", confirmed_by_user=True,
        )["status"] == "ok"
        engine = ProjectContextAssetExtractionEngine(owner.state, scope_directory=owner.scope_directory)
        result = engine.run_event(ContextEvent(identity.user_id, "index_workspace", "test", workspace_path=str(project)),
                                  identity, workspace, owner.state.get_policies())
        for artifact_id in result["local_artifact_ids"]:
            sync_until_bound(owner, artifact_id, central)
        cookie = login("gz1001")
        data = request("/api/live", cookie)[2]["current"]
        assert data["governance"] == "public"
        assert not any("工作进度" in warning for warning in data["warnings"])
        documents = [entry for entry in data["items"] if entry["kind"] == "docs"]
        assert documents
        for item in documents:
            route = f"/api/live/source/{data['id']}/{item['id']}"
            status, _, body = request(route, cookie)
            assert status == 200, body
            assert body["format"] == "text"
            assert body["content"].strip()
            assert request(route)[0] == 401
    finally:
        stop_server(owner_http)
