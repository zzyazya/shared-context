import json
import subprocess
import sys
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from shared_context.contracts.work_intent import WORK_INTENT_TYPES


@pytest.fixture(scope="module")
def preview():
    entry = Path(__file__).resolve().parents[1] / "web" / "serve.py"
    with subprocess.Popen(
        [sys.executable, str(entry), "--port", "0"],
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            address = urlsplit(process.stdout.readline().split()[-1])
            assert address.hostname == "127.0.0.1"
            yield address
        finally:
            process.terminate()


def fetch(preview, path, method="GET", headers=None):
    connection = HTTPConnection(preview.hostname, preview.port, timeout=4)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.headers, response.read()
    finally:
        connection.close()


def test_preview_assets_and_health(preview):
    assert json.loads(fetch(preview, "/health")[2]) == {"status": "ok", "mode": "demo"}
    for asset in ("/", "/styles.css", "/app.js", "/icons.js", "/landscape.svg", "/mark.svg"):
        status, headers, data = fetch(preview, asset)
        assert status == 200 and data
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert fetch(preview, asset, "HEAD")[2] == b""


def test_preview_only_exposes_demo(preview):
    for path in ("/serve.py", "/.env", "/../shared-context.config.json", "/static/", "/projects/list"):
        assert fetch(preview, path)[0] == 404
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert fetch(preview, "/api/demo", method)[0] == 501


def test_demo_links_and_reporting(preview):
    status, _, data = fetch(preview, "/api/demo")
    payload = json.loads(data)
    assert status == 200 and payload["mode"] == "demo"
    assert len({project["id"] for project in payload["projects"]}) >= 2
    for project in payload["projects"]:
        members = {person["id"] for person in project["members"]}
        groups = {module["id"] for module in project["groups"]}
        items = project["items"]
        assert len({item["id"] for item in items} | members) == len(items) + len(members)
        assert {item["kind"] for item in items} == {"work", "docs", "designs", "methods"}
        assert all(item["owner"] in members for item in items)
        assert all(item["group"] in groups for item in items if item["kind"] != "methods" or "group" in item)
        assert all(module["owner"] in members for module in project["groups"])
        tasks = [item for item in items if item["kind"] == "work"]
        assert {task["group"] for task in tasks} == groups
        blocked = [task for task in tasks if task["status"] == "已阻塞"]
        assert blocked and all(task["text"] for task in blocked)
        assert all(task["status"] == "已完成" for task in tasks if task.get("action") == "完成了工作项")


def test_knowledge_categories_are_independent_of_availability(preview):
    projects = json.loads(fetch(preview, "/api/demo")[2])["projects"]
    docs = [item for project in projects for item in project["items"] if item["kind"] == "docs"]
    assert {item["resource_type"] for item in docs} >= {
        "project_skill", "project_rule", "project_workflow", "document", "unknown",
    }
    assert any(item["extra"] == "离线" and item["resource_type"] != "unknown" for item in docs)
    assert any(not item["extra"] and item["resource_type"] == "unknown" for item in docs)


def test_personal_handbook_projection(preview):
    for project in json.loads(fetch(preview, "/api/demo")[2])["projects"]:
        cards = [item for item in project["items"] if item["kind"] == "methods"]
        assert {item["resource_type"] for item in cards} == {
            "user_lexicon_entry", "user_judgment_lens", "user_method_playbook",
            "user_collaboration_protocol",
        }
        assert {item["inferred"] for item in cards} == {True, False}
        assert all(item["context"] and item["advice"] and item["boundary"] for item in cards)
        assert all("evidence" not in item and "conversation" not in item for item in cards)


def test_sources_are_loaded_separately_and_scoped_to_the_project(preview):
    projects = json.loads(fetch(preview, "/api/demo")[2])["projects"]
    formats = set()
    for project in projects:
        for item in project["items"]:
            assert not {"sections", "columns", "rows", "content"} & item.keys()
            if "source_format" not in item:
                continue
            assert item["kind"] in {"work", "designs", "docs"}
            assert not (item["kind"] == "docs" and item["extra"])
            path = f"/api/demo/source/{project['id']}/{item['id']}"
            status, headers, data = fetch(preview, path)
            assert status == 200 and headers["Cache-Control"] == "no-store"
            source = json.loads(data)
            formats.add(source["format"])
            assert source["format"] == item["source_format"]
            if source["format"] == "table":
                assert all(len(row) == len(source["columns"]) for row in source["rows"])
            elif source["format"] == "article":
                assert all(heading and content for heading, content in source["sections"])
            else:
                assert source["content"].strip()
    assert formats == {"article", "table", "text"}
    island = json.loads(fetch(preview, "/api/demo/source/island/n0-1")[2])
    harbor = json.loads(fetch(preview, "/api/demo/source/harbor/n0-1")[2])
    assert island != harbor
    assert "潮位" in str(harbor) and "潮位" not in str(island)


def test_unavailable_and_private_sources_have_no_route(preview):
    for key in ("island/n0-3", "island/n2-2", "island/h-guide", "island/n0-4",
                "harbor/n4-1", "missing/n0-1", "island/../../serve.py"):
        assert fetch(preview, "/api/demo/source/" + key)[0] == 404


def test_inbox_only_contains_demo_recipient_handoffs(preview):
    status, headers, payload = fetch(preview, "/api/demo/inbox")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    inbox = json.loads(payload)
    projects = json.loads(fetch(preview, "/api/demo")[2])["projects"]
    assert set(inbox["projects"]) == {project["id"] for project in projects}
    for project in projects:
        members = {member["id"] for member in project["members"]}
        assert inbox["viewer"] == project["members"][0]["id"]
        records = {item["id"]: item for item in project["items"]}
        received = inbox["projects"][project["id"]]
        assert len({entry["id"] for entry in received}) == len(received)
        assert {entry["intent_type"] for entry in received} == set(WORK_INTENT_TYPES)
        for entry in received:
            assert entry["owner"] in members - {inbox["viewer"]}
            assert entry["id"] not in records and entry["revision"] > 0
            assert entry["next_action"] and entry["goal"] and entry["text"]
            assert records[entry["design"]]["kind"] == "designs"
            assert records[entry["design"]]["group"] == entry["group"]
            assert entry["source_format"] == "handoff" and "sections" not in entry
            path = f"/api/demo/source/{project['id']}/{entry['id']}"
            source = json.loads(fetch(preview, path)[2])
            assert source["sections"] and source["format"] == "handoff"
            assert [asset["kind"] for asset in source["materials"]] == entry["material_kinds"]
    assert fetch(preview, "/api/demo/inbox", "POST")[0] == 501


def test_handoff_materials_and_video_seeking(preview):
    source = json.loads(fetch(preview, "/api/demo/source/island/feedback-fog")[2])
    assets = {item["kind"]: item["url"] for item in source["materials"]}
    assert fetch(preview, assets["image"])[2].startswith(b"\x89PNG")
    assert fetch(preview, assets["document"])[1].get_content_type() == "text/html"
    video = assets["video"]
    status, headers, data = fetch(preview, video)
    assert status == 200 and headers["Content-Type"] == "video/webm"
    assert data.startswith(b"\x1aE\xdf\xa3")
    for request, start, end in (("0-31", 0, 32), ("-12", len(data)-12, len(data)), ("64-", 64, len(data))):
        status, headers, chunk = fetch(preview, video, headers={"Range": "bytes=" + request})
        assert status == 206 and chunk == data[start:end]
        assert headers["Content-Range"] == f"bytes {start}-{end - 1}/{len(data)}"
    assert fetch(preview, video, headers={"Range": "bytes=99-1"})[0] == 416
    assert fetch(preview, "/api/demo/source/harbor/feedback-fog")[0] == 404
