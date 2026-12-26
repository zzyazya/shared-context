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


def test_web_workspace_follows_broker_lifetime_only_when_configured(tmp_path, monkeypatch):
    from shared_context.central.http_server import make_broker_server

    team = tmp_path / "team"
    config = tmp_path / "web-workspace.json"
    config.write_text(json.dumps({"host": "127.0.0.1", "port": 0}), encoding="utf8")
    # By default legacy web workspace is retired even when web-workspace.json exists.
    with make_broker_server("127.0.0.1", 0, team, token="test-broker") as server:
        assert server.workspace_server is None
        assert server.workspace_status == "retired"
    monkeypatch.setenv("SHARED_CONTEXT_ENABLE_LEGACY_WEB_WORKSPACE", "1")
    config.unlink()
    with make_broker_server("127.0.0.1", 0, team, token="test-broker") as server:
        assert server.workspace_server is None
    config.write_text(json.dumps({"host": "127.0.0.1", "port": 0}), encoding="utf8")
    with make_broker_server("127.0.0.1", 0, team, token="test-broker") as server:
        assert server.workspace_status == "running"
        web = server.workspace_server
        assert web.config["central"]["url"] == f"http://127.0.0.1:{server.server_port}"
        connection = HTTPConnection("127.0.0.1", web.server_port, timeout=3)
        try:
            connection.request("GET", "/health")
            assert json.loads(connection.getresponse().read()) == {"status": "ok", "mode": "live"}
        finally:
            connection.close()
    assert web.socket.fileno() == -1
    config.write_text(json.dumps({"host": "0.0.0.0", "port": 0}), encoding="utf8")
    with make_broker_server("127.0.0.1", 0, team, token="test-broker") as server:
        assert server.workspace_status.startswith("failed:")
        assert server.workspace_server is None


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


def test_web_refresh_includes_viewer_and_visible_authors_without_private_cards(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "web"))
    from workspace import project_data

    project = dict(project_id="test", display_name="Example", governance_state="private",
                   workspace_ids=["ws"], member_user_ids=["gz1002"], maintainers=[])
    requests = []
    revision = 1

    def call(path, body):
        if path == "/web/resources":
            return {"status": "ok", "resources": [{
                "resource_type": "design_artifact", "title": "Design", "owner_user_id": "gz1003",
                "source": {"metadata": {"route_scope": "design_thinking"}},
                "exact_selector": {"plane": "artifact", "resource_id": "private-reference"},
                "design_artifact_members": [
                    {"title": "Child", "allowed_read_operations": ["full_text"],
                     "exact_selector": {"plane": "artifact", "resource_id": "child-resource"}},
                    {"title": "Summary", "allowed_read_operations": ["summary"],
                     "exact_selector": {"plane": "artifact", "resource_id": "summary-resource"}},
                ],
            }]}
        assert path == "/user-handbook/search"
        owner = body["query"]["owner_user_id"]
        requests.append(owner)
        card = dict(owner_user_id=owner, title="Method", summary="Visible", maintenance_state="clean",
                    resource_type="user_method_playbook", canonical_resource_id=owner,
                    resolved_revision=revision, content_hash="visible-content-hash", grant_state="active", lifecycle_status="active",
                    grant_id="grant", scope_ref="team")
        return {"status": "ok", "results": [card, dict(card, grant_id="", title="Private"),
                                            dict(card, grant_state="revoked", title="Revoked")]}

    first, references = project_data(call, project, "gz1001")
    assert requests == ["gz1001", "gz1002", "gz1003"]
    methods = [item for item in first["items"] if item["kind"] == "methods"]
    assert len(methods) == 3 and all(item["title"] == "Method" for item in methods)
    for method in methods:
        selector = references[method["id"]][1]
        assert selector["resolved_revision"] == revision and selector["grant_id"] == "grant"
        assert selector["content_hash"] == "visible-content-hash"
    assert "visible-content-hash" not in json.dumps(first)
    design = next(item for item in first["items"] if item["kind"] == "designs")
    child, summary = design["documents"]
    assert references[child["id"]][1]["resource_id"] == "child-resource"
    assert "id" not in summary
    assert "exact_selector" not in json.dumps(first)
    revision += 1
    second, _ = project_data(call, project, "gz1001")
    assert not {item["id"] for item in methods} & {item["id"] for item in second["items"]}


def test_related_plan_requires_unique_visible_alias_in_same_scope(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "web"))
    from workspace import project_data

    project = dict(project_id="test", display_name="Test", workspace_ids=["ws"], governance_state="private",
                   maintainers=[], member_user_ids=[])

    def design(plane, name, scope):
        return {"title": name, "exact_selector": {"plane": plane, "resource_id": name, "scope_ref": scope},
                "source": {"metadata": {"route_scope": "design_thinking", "design_domain": "product",
                                         "design_object_key": name, "object_aliases": ["扫雷房炸弹"]}}}

    rows = [design("generated", "状态机", "project"), design("artifact", "玩法", "project"),
            design("artifact", "其他项目", "another")]

    def load():
        data, _ = project_data(lambda path, body: {"status": "ok", "resources": rows}, project, "gz1001")
        return {row["title"]: row for row in data["items"]}

    result = load()
    assert result["状态机"]["related_plan_id"] == result["玩法"]["id"]
    assert result["状态机"]["documents"] == []
    rows.append(design("artifact", "音效", "project"))
    assert "related_plan_id" not in load()["状态机"]


def test_history_documents_are_read_through_the_exact_parent_and_page(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "web"))
    import broker
    from workspace import project_data

    record = dict(project_id="demo", display_name="Demo", governance_state="private",
                  maintainers=[], member_user_ids=[], workspace_ids=["workspace"])
    parent = {"plane": "generated", "scope_ref": "scope", "canonical_revision": 7}
    member = dict(title="Same", canonical_view_id="cview_child", canonical_resource_id="artifact",
                  governed_scope_ref="scope", full_version_digest="expected", binding_display="docs/plan.md")
    resource = dict(resource_type="design_evolution", title="Same", exact_selector=parent,
                    source={"metadata": {"design_domain": "product", "design_object_key": "feature"}},
                    design_artifact_members=[member])
    current = dict(resource, resource_type="design_artifact",
                   exact_selector={"plane": "artifact", "scope_ref": "scope"},
                   design_artifact_members=[])
    current["source"] = {"metadata": {**resource["source"]["metadata"], "route_scope": "design_thinking"}}
    other = {**current, "exact_selector": {"plane": "artifact", "scope_ref": "other"}}
    data, refs = project_data(lambda path, body: {"status": "ok", "resources": [resource, current, other]},
                              record, "gz1001")
    note, spec, separate = data["items"]
    assert note["design_group"] == spec["design_group"] != separate["design_group"]
    document = note["documents"][0]
    assert document["filename"] == "plan.md"
    assert "canonical_view_id" not in json.dumps(data)
    ref = refs[document["id"]]
    pages = []

    def read(path, body):
        assert path == "/generated/design-member/resolve"
        assert body["parent_exact_selector"] == parent and body["member_canonical_view_id"] == "cview_child"
        start = body["start_line"]
        pages.append(start)
        return dict(status="ok", parent_exact_selector=parent, operation="full_text",
                    artifact_exact_selector=dict(plane="artifact", canonical_resource_id="artifact",
                                                 canonical_view_id="cview_child", scope_ref="scope", content_digest="expected"),
                    result=dict(status="readable_now", loaded_mode="full_text", resource_id="cview_child",
                                content_hash="expected", content=f"line {start}", start_line=start,
                                next_start_line=start + 1, at_source_end=start == 2))

    assert broker.source_content(read, ref) == "line 1\nline 2"
    assert pages == [1, 2]
    with pytest.raises(broker.Unavailable):
        broker.source_content(lambda path, body: {**read(path, body), "parent_exact_selector": {}}, ref)
    with pytest.raises(broker.Unavailable, match="离线"):
        broker.source_content(lambda *_: {"result": {"status": "owner_offline"}}, ref)


def test_design_outline_separates_topics_and_binds_legacy_guide_to_body(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "web"))
    import design_outline
    monkeypatch.setattr(design_outline, "GUIDES", tmp_path)
    legacy = "## 当前摘要\n现行方案\n## 演进过程\n历史决定\n\n后续依据"
    filename = hashlib.sha256(legacy.encode()).hexdigest() + ".md"
    (tmp_path / filename).write_text("### 能力\n- 配置｜原值 → 新值｜实测调整｜1,2", encoding="utf8")
    assert design_outline.design_outline(legacy)[0]["changes"][0]["paragraphs"] == [1, 2]
    assert not design_outline.design_outline(legacy + "新增内容")
    modern = "## 演进过程\n### A\n- 触发｜甲 → 乙｜修复\n### B\n- 行为｜新增｜需求"
    assert [group["title"] for group in design_outline.design_outline(modern)] == ["A", "B"]
    assert not design_outline.design_outline(modern + "\n不完整")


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


def test_web_inbox_launch_cli_for_agent_actionable_only(live_stack, tmp_path, monkeypatch):
    from shared_context.plugin import agent_launcher

    central, _, endpoint, request, login = live_stack
    central.maintenance_stop_event.set()
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))

    captured_launches: list[dict] = []
    original_launch = agent_launcher.VisibleAgentLauncher.launch

    def _dry_launch(self, *args, **kwargs):
        kwargs["dry_run"] = True
        res = original_launch(self, *args, **kwargs)
        captured_launches.append(res)
        return res

    monkeypatch.setattr(agent_launcher.VisibleAgentLauncher, "launch", _dry_launch)

    sender = endpoint("gz1001")
    endpoint("gz1003")

    # Start a live Sidecar for recipient gz1002 so Broker can forward /owner/collaboration/launch to gz1002's own Sidecar.
    recip_home = tmp_path / "gz1002"
    recip_http = make_sidecar_server("127.0.0.1", 0, recip_home, token="recip-web-launch-tok")
    recip_http.maintenance_stop_event.set()
    threading.Thread(target=recip_http.serve_forever, daemon=True).start()
    try:
        write_runtime_config(
            recip_home,
            f"http://127.0.0.1:{central.server_port}",
            owner_url=f"http://127.0.0.1:{recip_http.server_port}",
            owner_token="recip-web-launch-tok",
        )
        recip = LocalSidecar(recip_home)
        recip_id = recip.state.register_identity("gz1002", team_id="team-a", display_name="李四")
        recip_ws = tmp_path / "ws-gz1002"
        recip_ws.mkdir()
        recip.state.enable_workspace(recip_ws, workspace_id="sample-ws")
        recip.refresh_identity_binding()
        assert recip._register_owner_endpoint(recip_id)["status"] == "ok"

        created = sender.team.ensure_workspace_project(
            workspace_id="sample-ws", display_name="Sample Project", aliases=[], repo_fingerprints=[]
        )
        assert created["status"] == "ok", created

        # Submit one agent-actionable handoff and one pure human 'notify' message to gz1002.
        handoff_snap = {
            "handoff_id": "handoff-actionable-1",
            "intent_id": "intent-act-1",
            "intent_revision": 1,
            "workspace_id": "sample-ws",
            "recipients": [{"kind": "user", "ref": "gz1002"}],
            "intent": {
                "intent_type": "bug_diagnosis",
                "collaboration_mode": "handoff",
                "title": "请排查音效问题",
                "problem": "开关门偶现漏播",
                "goal": "定位并修复",
                "next_action": "结合 Lua 差异排查",
            },
        }
        notify_snap = {
            "handoff_id": "handoff-notify-1",
            "intent_id": "intent-not-1",
            "intent_revision": 1,
            "workspace_id": "sample-ws",
            "recipients": [{"kind": "user", "ref": "gz1002"}],
            "intent": {
                "intent_type": "general_intent",
                "collaboration_mode": "notify",
                "title": "日常结论同步",
                "goal": "已改完读条时间，仅同步给你知悉，不用操作。",
                "next_action": "阅读并确认",
            },
        }
        assert sender.team.submit_work_handoff(handoff_snap)["status"] == "ok"
        assert sender.team.submit_work_handoff(notify_snap)["status"] == "ok"

        recip_cookie = login("gz1002")
        other_cookie = login("gz1003")

        # 1. Web inbox exposes collaboration_mode for UI gating.
        inbox_data = request("/api/live/inbox", recip_cookie)[2]["projects"]
        items = next(iter(inbox_data.values()))
        by_id = {item["id"]: item for item in items}
        assert by_id["handoff-actionable-1"]["collaboration_mode"] == "handoff"
        assert by_id["handoff-notify-1"]["collaboration_mode"] == "notify"

        # 2. Pure human 'notify' item is rejected server-side from CLI launch!
        notify_status, _, _ = request(
            "/api/live/inbox/launch-cli",
            recip_cookie,
            {"handoff_id": "handoff-notify-1", "agent": "codex"},
        )
        assert notify_status != 200
        assert captured_launches == []

        # 3. Unauthorized non-recipient gz1003 cannot launch gz1002's handoff!
        unauth_status, _, _ = request(
            "/api/live/inbox/launch-cli",
            other_cookie,
            {"handoff_id": "handoff-actionable-1", "agent": "codex"},
        )
        assert unauth_status == 403
        assert captured_launches == []

        # 4. Agent-actionable handoff launches on gz1002's own Sidecar and marks Broker status acknowledged!
        ok_status, _, ok_body = request(
            "/api/live/inbox/launch-cli",
            recip_cookie,
            {"handoff_id": "handoff-actionable-1", "agent": "codex"},
        )
        assert ok_status == 200, ok_body
        assert ok_body["status"] == "ok", ok_body
        assert len(captured_launches) == 1
        assert captured_launches[0]["history_persisted"] is True
        assert recip.read_work_intent(handoff_id="handoff-actionable-1")["recipient_status"] == "acknowledged"
    finally:
        stop_server(recip_http)


def test_web_live_changed_files_grouped_by_git_root_and_owner_mutations(live_stack, tmp_path):
    import subprocess
    from shared_context.contracts.conflict_review import repo_key_from_git_origin
    from shared_context.contracts.models import ProjectRecord

    _, _, endpoint, request, login = live_stack
    alice = endpoint("gz1001")
    bob = endpoint("gz1002")

    def _init_repo(path: Path, origin: str, files: dict[str, str]) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        for cmd in (
            ["git", "init", "-b", "main"],
            ["git", "config", "user.name", "T"],
            ["git", "config", "user.email", "t@example.com"],
            ["git", "remote", "add", "origin", origin],
        ):
            subprocess.run(cmd, cwd=str(path), check=True, capture_output=True)
        for rel, body in files.items():
            fp = path / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(body, encoding="utf-8", newline="\n")
        subprocess.run(["git", "add", "-A"], cwd=str(path), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)
        return path

    lua_origin = "https://git.internal/game/qz_luaworkspace.git"
    cfg_origin = "https://git.internal/game/qz_config.git"
    a_lua = _init_repo(tmp_path / "a_lua", lua_origin, {"Skill.lua": "return 1\n", "TempDebug.lua": "return 0\n"})
    b_lua = _init_repo(tmp_path / "b_lua", lua_origin, {"Skill.lua": "return 1\n"})
    a_cfg = _init_repo(tmp_path / "a_cfg", cfg_origin, {"Item.xlsx": "v1\n"})

    alice.state.enable_workspace(a_lua, workspace_id="qz_luaworkspace")
    alice.state.enable_workspace(a_cfg, workspace_id="qz_config")
    bob.state.enable_workspace(b_lua, workspace_id="qz_luaworkspace")

    assert alice.team.ensure_workspace_project(
        workspace_id="qz_luaworkspace", display_name="119-Lua", aliases=[], repo_fingerprints=[]
    )["status"] == "ok"
    assert alice.team.ensure_workspace_project(
        workspace_id="qz_config", display_name="119-Config", aliases=[], repo_fingerprints=[]
    )["status"] == "ok"

    # Both edit Skill.lua (overlap!); Alice also edits mistaken TempDebug.lua + Item.xlsx in second Git root!
    (a_lua / "Skill.lua").write_text("return 10\n", encoding="utf-8", newline="\n")
    (a_lua / "TempDebug.lua").write_text("return 999\n", encoding="utf-8", newline="\n")
    (a_cfg / "Item.xlsx").write_text("v2-alice\n", encoding="utf-8", newline="\n")
    (b_lua / "Skill.lua").write_text("return 20\n", encoding="utf-8", newline="\n")

    assert alice.sync_conflict_presence(force=True)["synced"] == 2
    assert bob.sync_conflict_presence(force=True)["synced"] == 1

    alice_cookie = login("gz1001")
    bob_cookie = login("gz1002")

    # Resolve hashed Web project IDs for qz_luaworkspace and qz_config
    st, _, home_data = request("/api/live", alice_cookie)
    assert st == 200
    proj_by_name = {p["name"]: p["id"] for p in home_data["projects"]}
    pid = proj_by_name["119-Lua"]
    cfg_pid = proj_by_name["119-Config"]

    # 1a. Single-project GET /api/live/changes shows qz_luaworkspace (with both machines' Git roots & Skill.lua overlap)
    st, _, lua_changes = request(f"/api/live/changes?project={pid}", alice_cookie)
    assert st == 200 and lua_changes["status"] == "ok"
    assert lua_changes["summary"]["total_repos"] == 1
    assert lua_changes["summary"]["overlap_files"] == 1
    assert {u["user_id"] for u in lua_changes["users"]} == {"gz1001", "gz1002"}

    # 1b. Cross-repo toggle (all_repos=1) groups BOTH authorized Git roots (qz_luaworkspace + qz_config)!
    st, _, changes = request(f"/api/live/changes?project={pid}&all_repos=1", alice_cookie)
    assert st == 200 and changes["status"] == "ok"
    assert changes["summary"]["total_repos"] == 2
    assert changes["summary"]["overlap_files"] == 1
    assert {u["user_id"] for u in changes["users"]} == {"gz1001", "gz1002"}

    lua_key = repo_key_from_git_origin(lua_origin)
    cfg_key = repo_key_from_git_origin(cfg_origin)
    repos_by_key = {r["repo_key"]: r for r in changes["repos"]}
    assert set(repos_by_key) == {lua_key, cfg_key}
    assert any("a_lua" in r for r in repos_by_key[lua_key]["repo_roots"])
    assert any("b_lua" in r for r in repos_by_key[lua_key]["repo_roots"])
    assert any("a_cfg" in r for r in repos_by_key[cfg_key]["repo_roots"])
    skill_alice = next(
        f for f in repos_by_key[lua_key]["files"]
        if f["rel_path"] == "Skill.lua" and f["user_id"] == "gz1001"
    )
    assert skill_alice["overlap_count"] == 2
    assert skill_alice["is_owner"] is True

    # 2. User filter works cleanly
    st, _, only_bob = request(f"/api/live/changes?project={pid}&user=gz1002", alice_cookie)
    assert st == 200
    assert only_bob["summary"]["total_files"] == 1
    assert only_bob["repos"][0]["files"][0]["user_id"] == "gz1002"

    # 3. Bob CANNOT delete Alice's file (strict owner-only ACL -> 403)
    st, _, _ = request(
        "/api/live/changes/mutate",
        bob_cookie,
        {"action": "remove_file", "repo_key": lua_key, "rel_path": "TempDebug.lua"},
    )
    assert st == 403

    # 4. Alice deletes her mistaken TempDebug.lua -> removed & suppressed so Sidecar sync does NOT re-add it!
    st, _, rm = request(
        "/api/live/changes/mutate",
        alice_cookie,
        {"action": "remove_file", "repo_key": lua_key, "rel_path": "TempDebug.lua"},
    )
    assert st == 200 and rm["status"] == "ok" and rm["suppressed"] is True

    # Sidecar force re-syncs unchanged TempDebug.lua -> Broker keeps it suppressed!
    assert alice.sync_conflict_presence(force=True)["status"] == "ok"
    st, _, after_rm = request(f"/api/live/changes?project={pid}&user=gz1001", alice_cookie)
    alice_lua_paths = {
        f["rel_path"]
        for r in after_rm["repos"] if r["repo_key"] == lua_key
        for f in r["files"]
    }
    assert "TempDebug.lua" not in alice_lua_paths
    assert "Skill.lua" in alice_lua_paths
    assert any(s["rel_path"] == "TempDebug.lua" for s in after_rm["suppressed"])

    # 5. Alice restores suppression -> next Sidecar sync brings TempDebug.lua back!
    st, _, rest = request(
        "/api/live/changes/mutate",
        alice_cookie,
        {"action": "restore_suppressed", "repo_key": lua_key, "rel_path": "TempDebug.lua"},
    )
    assert st == 200 and rest["restored"] is True
    assert alice.sync_conflict_presence(force=True)["status"] == "ok"
    st, _, after_restore = request(f"/api/live/changes?project={pid}&user=gz1001", alice_cookie)
    alice_lua_paths2 = {
        f["rel_path"]
        for r in after_restore["repos"] if r["repo_key"] == lua_key
        for f in r["files"]
    }
    assert "TempDebug.lua" in alice_lua_paths2

    # 6. Alice manually adds a file on the Web (manual_web survives Sidecar sync!), then clears her own repo!
    st, _, added = request(
        "/api/live/changes/mutate",
        alice_cookie,
        {
            "action": "add_file",
            "project_id": cfg_pid,
            "repo_key": cfg_key,
            "repo_name": "a_cfg",
            "repo_root": str(a_cfg).replace("\\", "/"),
            "rel_paths": ["Tables/Event.xlsx"],
            "change_kind": "A",
        },
    )
    assert st == 200 and added["added_count"] == 1
    assert alice.sync_conflict_presence(force=True)["status"] == "ok"
    st, _, with_manual = request(f"/api/live/changes?project={cfg_pid}&user=gz1001&repo={cfg_key}", alice_cookie)
    cfg_files = {f["rel_path"]: f for f in with_manual["repos"][0]["files"]}
    assert "Tables/Event.xlsx" in cfg_files
    assert cfg_files["Tables/Event.xlsx"]["provenance"] == "manual_web"

    st, _, cleared = request(
        "/api/live/changes/mutate",
        alice_cookie,
        {"action": "clear_repo", "repo_key": lua_key},
    )
    assert st == 200 and cleared["status"] == "ok"
    st, _, after_clear = request(f"/api/live/changes?project={pid}&repo={lua_key}", alice_cookie)
    # Alice cleared her own files in lua_key, while Bob's Skill.lua stays intact!
    remaining_users = {f["user_id"] for f in after_clear["repos"][0]["files"]}
    assert remaining_users == {"gz1002"}

    # 7. Static assets serve the new changes tab cleanly
    st_js, _, js_bytes = request("/app.js")
    assert st_js == 200 and b"changes: '\xe6\x94\xb9\xe5\x8a\xa8\xe6\x96\x87\xe4\xbb\xb6'" in js_bytes
