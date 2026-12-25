"""Member-authorized, read-only Broker requests for the web workspace."""

import argparse
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit
import webbrowser


class Unavailable(Exception):
    pass


class LoginRequired(Exception):
    pass


class LoginThrottled(Exception):
    pass


class Forbidden(Unavailable):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def local_config(home):
    return read_json(home / "config.json")


def post(config, route, payload, *, session="", device=None, binary=False):
    upstream = urlsplit(config["central"]["url"])
    if upstream.scheme not in ("http", "https") or not upstream.hostname or upstream.username:
        raise Unavailable("中央服地址配置无效")
    if (route in {"/web/password-login", "/web/register"} and upstream.scheme == "http"
            and upstream.hostname not in {"127.0.0.1", "localhost", "::1"}):
        raise Unavailable("密码服务需要同机回环地址或 HTTPS 中央服")
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + config["central"]["token"]}
    if session:
        headers["X-Shared-Context-Web"] = session
    if device:
        headers["X-Shared-Context-Endpoint"] = device["endpoint_id"]
        headers["X-Shared-Context-Endpoint-Token"] = config["owner_endpoint"]["token"]
    transport = http.client.HTTPSConnection if upstream.scheme == "https" else http.client.HTTPConnection
    connection = transport(upstream.hostname, upstream.port, timeout=10)
    streaming = False
    try:
        connection.request("POST", route, json.dumps(payload), headers)
        response = connection.getresponse()
        if response.status == 401:
            reason = json.loads(response.read(8192)).get("error", "")
            if reason == "web_login_busy":
                raise LoginThrottled
            if not session or reason in {"web_session_expired", "endpoint_not_registered_or_inactive"}:
                raise LoginRequired
            if reason in {
                "web_feedback_resource_forbidden",
                "web_curation_owner_or_maintainer_required",
                "web_design_curation_forbidden",
                "web_method_owner_required",
                "work_handoff_recipient_not_found",
                "conflict_file_owner_required",
                "web_conflict_project_forbidden",
                "web_read_only",
            }:
                raise Forbidden("当前账号无权执行此操作")
            raise Unavailable("当前账号无权读取此内容")
        if response.status == 403:
            raise Forbidden("当前账号无权执行此操作")
        if response.status == 409:
            raise Unavailable("资料版本已变更，请刷新列表")
        if response.status != 200:
            raise Unavailable("中央服未能提供此内容")
        if binary and response.getheader("Content-Type") == "application/octet-stream":
            streaming = True
            return response, connection
        data = response.read(12 * 1024 * 1024 + 1)
        if len(data) > 12 * 1024 * 1024 or binary:
            raise Unavailable("内容过大或附件暂不可用")
        return json.loads(data)
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise Unavailable("无法连接中央服或响应无效") from error
    finally:
        if not streaming:
            connection.close()


def issue_code(home, site=None):
    config = local_config(home)
    if not config["owner_endpoint"].get("token"):
        config["owner_endpoint"]["token"] = read_json(home / "runtime/services/sidecar-auth/auth.json")["token"]
    device = read_json(home / "device.json")
    if site:
        endpoint = device["endpoint_id"]
        transport = http.client.HTTPSConnection if site.scheme == "https" else http.client.HTTPConnection
        connection = transport(site.hostname, site.port, timeout=8)
        try:
            connection.request("POST", "/api/live/challenge", json.dumps({"endpoint_id": endpoint}),
                               {"Content-Type": "application/json", "X-Workspace-Request": "1"})
            response = connection.getresponse()
            if response.status != 200:
                raise Unavailable("登录服务暂不可用")
            nonce = json.loads(response.read(2048))["nonce"]
        finally:
            connection.close()
        if not isinstance(nonce, str) or len(nonce) != 32 or not all(char.isascii() and (char.isalnum() or char in "_-") for char in nonce):
            raise Unavailable("登录请求无效")
        message = f"shared-context-web-login.v1\n{endpoint}\n{nonce}".encode()
        proof = hmac.digest(config["owner_endpoint"]["token"].encode(), message, "sha256").hex()
        return f"{nonce}.{proof}"
    result = post(config, "/web/issue-code", {}, device=device)
    if not result.get("code"):
        raise Unavailable("中央服尚未启用网页登录")
    return result["code"]


def key(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:32]


def project_key(project):
    return key("project", project["project_id"])


def workspace_hint(project, workspace):
    return {"workspace_id": workspace, "display_name": project["display_name"], "root_path": ""}


def source_content(call, reference):
    kind, selector, workspace = reference
    if kind == "generated":
        result = call("/generated/read", {
            "canonical_resource_id": selector["canonical_resource_id"],
            "exact_revision": selector["canonical_revision"], "operation": "full_text",
            "scope_ref": selector["scope_ref"], "grant_id": selector["grant_id"],
        })
        if (result.get("status") != "readable_now"
                or result.get("content_hash") != selector["content_digest"]
                or result.get("resolved_revision") != selector["canonical_revision"]
                or result.get("scope_ref") != selector["scope_ref"]
                or result.get("grant_id") != selector["grant_id"]):
            raise Unavailable("设计版本已变更或授权失效")
        return result["content"]
    if kind == "work":
        result = call("/public-project-work/context", {
            "project_id": selector["project_id"], "selector": selector, "operation": "full_text",
        })
        if result.get("exact_selector") != selector or not isinstance(result.get("content"), str):
            raise Unavailable("暂无可读工作记录或记录已更新")
        return result["content"]
    if kind == "design_member":
        parent, child = selector, workspace
        request = {"parent_exact_selector": parent, "member_canonical_view_id": child["canonical_view_id"],
                   "operation": "full_text", "line_count": 400, "start_line": 1}
        return read_pages(call, request, child["full_version_digest"], child)
    request = {"resource_id": selector["resource_id"], "requester": {}, "workspace": workspace,
               "exact_selector": selector, "operation": "full_text", "line_count": 400, "start_line": 1}
    if kind == "artifact":
        request.update(expected_canonical_record_revision=selector["canonical_record_revision"],
                       expected_canonical_view_revision=selector["canonical_view_revision"],
                       expected_full_content_digest=selector["content_digest"])
    return read_pages(call, request, selector["content_digest"])


def read_pages(call, request, digest, child=None):
    chunks = []
    selected = None
    for _ in range(16):
        if child is not None:
            envelope = call("/generated/design-member/resolve", dict(request))
            result = envelope.get("result", {})
            if result.get("status") == "readable_now":
                actual = envelope.get("artifact_exact_selector", {})
                if (envelope.get("status") != "ok" or envelope.get("operation") != "full_text"
                        or envelope.get("parent_exact_selector") != request["parent_exact_selector"]
                        or actual.get("plane") != "artifact" or actual.get("content_digest") != digest
                        or actual.get("canonical_resource_id") != child["canonical_resource_id"]
                        or actual.get("canonical_view_id") != child["canonical_view_id"]
                        or actual.get("scope_ref") != child["governed_scope_ref"]
                        or result.get("resource_id") != child["canonical_view_id"]
                        or result.get("start_line") != request["start_line"]
                        or (selected is not None and selected != actual)):
                    raise Unavailable("历史引用的版本不匹配，请刷新后重新选择")
                selected = actual
            elif result.get("reason") == "design_member_owner_read_response_invalid":
                raise Unavailable("来源端返回的文档格式无法验证，请检查服务版本")
        else:
            result = call("/read-through-slice", {**request, "nonce": secrets.token_hex(16)})
        if result.get("status") != "readable_now" or result.get("loaded_mode") != "full_text":
            raise Unavailable({
                "stale": "资料版本已变化，请刷新列表", "owner_offline": "来源设备离线，暂时只能查看摘要",
                "missing": "来源设备上找不到这个版本的文档",
                "needs_permission": "当前账号没有原文权限", "forbidden": "当前账号没有原文权限",
            }.get(result.get("status"), "暂时只能查看摘要，原文不可用"))
        if result.get("content_hash") != digest:
            raise Unavailable("原文版本与列表不一致，请刷新列表")
        chunks.append(result["content"])
        if result.get("at_source_end") is True:
            return "\n".join(chunks)
        if result.get("next_start_line", 0) <= request["start_line"]:
            break
        request["start_line"] = result["next_start_line"]
    raise Unavailable("原文不完整或超过网页阅读上限，请在 Agent 中查看")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="使用本机已登记的成员身份获取网页登录码")
    parser.add_argument("--home", type=Path, default=Path(os.getenv("SHARED_CONTEXT_HOME", Path.home() / ".shared-context")))
    parser.add_argument("--open", metavar="WEB_URL", help="在本机浏览器打开此中央服的网页入口")
    args = parser.parse_args()
    try:
        if args.open:
            site = urlsplit(args.open)
            if (site.scheme not in ("http", "https") or not site.hostname or site.username
                    or site.path not in ("", "/") or site.query or site.fragment):
                parser.error("请使用工作空间网站根地址")
        code = issue_code(args.home, site if args.open else None)
        if args.open:
            if not webbrowser.open(args.open.rstrip("/") + "/#signin=" + code):
                parser.exit(1, "未能打开默认浏览器。\n")
        else:
            print("一次性登录码（两分钟内有效）", code)
    except (KeyError, OSError, ValueError, LoginRequired, Unavailable):
        parser.exit(1, "请检查本机成员登记、状态目录和中央服连接。\n")
