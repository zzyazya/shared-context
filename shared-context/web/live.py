"""Authenticated web entry point. No demo routes or member credentials in the browser."""

import argparse
import hashlib
import http.client
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import secrets
import ssl
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

if __package__:
    from .broker import Forbidden, LoginRequired, LoginThrottled, Unavailable, local_config, post, source_content
    from .workspace import MEDIA_TYPES, authorized_projects, build_web_module_brief, handoff, handoff_content, inbox, project_data
    from .design_outline import design_outline
else:
    from broker import Forbidden, LoginRequired, LoginThrottled, Unavailable, local_config, post, source_content
    from workspace import MEDIA_TYPES, authorized_projects, build_web_module_brief, handoff, handoff_content, inbox, project_data
    from design_outline import design_outline


STATIC = Path(__file__).with_name("static")
PUBLIC = {
    "index.html": "text/html", "app.js": "text/javascript", "icons.js": "text/javascript",
    "styles.css": "text/css", "mark.svg": "image/svg+xml", "landscape.svg": "image/svg+xml",
}


class Session:
    def __init__(self, config, grant, address, lifetime):
        self.config = config
        self.grant = grant["session"]
        self.user = grant["user_id"]
        self.registered = grant.get("registered", True)
        self.address = address
        self.expires = time.monotonic() + min(grant["expires_in"], lifetime)
        self.references = {}
        self.lock = threading.Lock()

    def call(self, route, payload):
        return post(self.config, route, payload, session=self.grant)

    def records(self, project, query):
        data, references = project_data(self.call, project, self.user, query)
        with self.lock:
            if len(self.references) + len(references) > 3000:
                self.references.clear()
            self.references.update({(data["id"], identifier): ref for identifier, ref in references.items()})
        return data


class LiveHandler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        return

    def respond(self, status, data, mime="application/json", cookie=None):
        if mime == "application/json":
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'")
        if cookie is not None:
            secure = "; Secure" if self.server.secure else ""
            self.send_header("Set-Cookie", f"sc_live={cookie}; Path=/; HttpOnly; SameSite=Strict; "
                             f"Max-Age={self.server.lifetime if cookie else 0}{secure}")
        try:
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    def auth_body(self, path, address):
        length = int(self.headers.get("Content-Length", 0))
        if not 1 <= length <= 4096:
            raise LoginRequired
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise LoginRequired
        if self.server.trial_box and not (path == "/api/live/login" and set(body) == {"code"}):
            body = self.server.trial_box.open(address, path, body)
        return body

    def sign_in(self, path, session, sid, address):
        body = self.auth_body(path, address)
        if set(body) == {"code"} and path == "/api/live/login":
            grant = post(self.server.config, "/web/exchange", body)
        else:
            user_id = body.get("user_id")
            password = body.get("password")
            if not isinstance(user_id, str) or not re.fullmatch(r"gz[0-9]{4,5}", user_id.strip().lower()):
                return self.respond(400, {"error": "账号格式为 gz 加 4 或 5 位数字"})
            if not isinstance(password, str) or not 10 <= len(password) <= 128 or not password.strip():
                return self.respond(400, {"error": "本站密码须为 10 至 128 个字符，不能全为空格"})
            credentials = {"user_id": user_id.strip().lower(), "password": password}
            if path == "/api/live/register":
                if body.get("confirm_password") != password:
                    return self.respond(400, {"error": "两次输入的密码不一致"})
                if body.get("code"):
                    grant = post(self.server.config, "/web/exchange", {"code": body["code"]})
                    session = Session(self.server.config, grant, address, self.server.lifetime)
                if not session:
                    return self.respond(401, {"error": "请先完成一次成员身份验证"})
                if session.user != credentials["user_id"]:
                    if body.get("code"):
                        session.call("/web/logout", {})
                    return self.respond(403, {"error": "只能注册已验证的本人账号"})
                registered = session.call("/web/register", credentials)
                if registered.get("status") == "already_registered":
                    if body.get("code"):
                        session.call("/web/logout", {})
                    return self.respond(409, {"error": "该账号已注册，请使用原密码登录"})
                if registered.get("status") != "ok":
                    raise Unavailable("注册未完成")
                if not body.get("code"):
                    session.registered = True
                    return self.respond(200, {"status": "ok"})
                grant["registered"] = True
            else:
                try:
                    grant = post(self.server.config, "/web/password-login", credentials)
                except LoginRequired:
                    return self.respond(401, {"error": "账号或密码错误，或账号不可用"})
        if grant.get("status") != "ok":
            raise LoginRequired
        new_sid = secrets.token_urlsafe(32)
        with self.server.lock:
            self.server.sessions.pop(sid, None)
            self.server.sessions[new_sid] = Session(self.server.config, grant, address, self.server.lifetime)
        return self.respond(200, {"status": "ok"}, cookie=new_sid)

    def handle_api(self):
        address = self.client_address[0]
        if self.server.trial and ipaddress.ip_address(address) not in self.server.trial:
            return self.respond(403, {"error": "不在当前联调网段"})
        parsed = urlsplit(self.path)
        path = parsed.path
        if self.command == "GET":
            if path == "/nacl.js" and self.server.trial_box:
                return self.respond(200, self.server.trial_box.script, "text/javascript")
            name = "index.html" if path == "/" else path.removeprefix("/")
            if name in PUBLIC:
                data = (STATIC / name).read_bytes()
                if name == "index.html":
                    mode = b'trial' if self.server.trial_box else b'true'
                    if self.server.trial_box:
                        data = data.replace(b'<script type="module"', b'<script src="/nacl.js"></script><script type="module"')
                    data = data.replace(b'<html ', b'<html data-live="' + mode + b'" ')
                return self.respond(200, data, PUBLIC[name])
            if path == "/health":
                return self.respond(200, {"status": "ok", "mode": "live"})

        if self.command == "POST" and self.headers.get("X-Workspace-Request") != "1":
            return self.respond(403, {"error": "请求来源无效"})
        if self.command == "POST" and path == "/api/live/password-key" and self.server.trial_box:
            return self.respond(200, self.server.trial_box.issue(address))
        if self.command == "POST" and path == "/api/live/challenge":
            length = int(self.headers.get("Content-Length", 0))
            if not 1 <= length <= 512:
                raise LoginRequired
            endpoint = json.loads(self.rfile.read(length))["endpoint_id"]
            result = post(self.server.config, "/web/challenge", {"endpoint_id": endpoint})
            return self.respond(200, {"nonce": result["nonce"]})
        cookies = SimpleCookie(self.headers.get("Cookie", ""))
        sid = cookies["sc_live"].value if "sc_live" in cookies else ""
        with self.server.lock:
            now = time.monotonic()
            for expired in [key for key, value in self.server.sessions.items() if value.expires <= now]:
                del self.server.sessions[expired]
            session = self.server.sessions.get(sid)
            if session and session.address != address:
                raise LoginRequired
            if self.command == "POST" and path == "/api/live/logout":
                self.server.sessions.pop(sid, None)
        if self.command == "POST" and path in {"/api/live/login", "/api/live/register"}:
            return self.sign_in(path, session, sid, address)
        if not session:
            raise LoginRequired
        if self.command == "POST":
            if path == "/api/live/logout":
                try:
                    session.call("/web/logout", {})
                except (LoginRequired, Unavailable):
                    pass
                return self.respond(200, {"status": "ok"}, cookie="")
            return self.handle_live_mutation(path, session)

        if path == "/api/live" and not session.registered and parsed.query == "enroll=1":
            return self.respond(200, {"viewer": session.user, "registered": False,
                                      "expires_in": max(1, int(session.expires - time.monotonic()))})
        if path == "/api/live/diagnostics":
            return self.respond(200, session.call("/web/diagnostics", {}))
        projects = authorized_projects(session.call)
        if path == "/api/live/inbox":
            return self.respond(200, {"viewer": session.user, "projects": inbox(session.call, projects)})
        if path == "/api/live/changes":
            args = parse_qs(parsed.query, max_num_fields=6)
            pid = args.get("project", [next(iter(projects), "")])[0]
            if not projects or pid not in projects:
                return self.respond(404, {"error": "项目已不可访问，请重新选择"})
            record = projects[pid]
            all_repos = args.get("all_repos", ["0"])[0] == "1"
            user_filter = args.get("user", [""])[0][:32]
            repo_filter = args.get("repo", [""])[0][:128]
            include_stale = args.get("include_stale", ["1"])[0] != "0"
            return self.respond(
                200,
                session.call(
                    "/web/conflicts/files",
                    {
                        "project_id": "" if all_repos else record["project_id"],
                        "user_id": user_filter,
                        "repo_key": repo_filter,
                        "include_stale": include_stale,
                    },
                ),
            )
        if path == "/api/live/brief":
            args = parse_qs(parsed.query, max_num_fields=4)
            pid = args.get("project", [next(iter(projects), "")])[0]
            module = args.get("module", [""])[0][:120]
            if not projects or pid not in projects:
                return self.respond(404, {"error": "项目已不可访问，请重新选择"})
            data = session.records(projects[pid], module)
            return self.respond(200, build_web_module_brief(data, topic=module))
        if path == "/api/live":
            args = parse_qs(parsed.query, max_num_fields=3)
            pid = args.get("project", [next(iter(projects), "")])[0]
            if projects and pid not in projects:
                return self.respond(404, {"error": "项目已不可访问，请重新选择"})
            payload = {"viewer": session.user, "registered": session.registered,
                       "expires_in": max(1, int(session.expires - time.monotonic())), "projects": [
                {"id": identifier, "name": record["display_name"]} for identifier, record in projects.items()
            ]}
            if projects:
                payload["current"] = session.records(projects[pid], args.get("q", [""])[0][:160])
            return self.respond(200, payload)
        parts = path.split("/")
        if len(parts) not in (6, 7) or parts[:3] != ["", "api", "live"] or parts[4] not in projects:
            return self.respond(404, {})
        operation, pid, identifier = parts[3:6]
        record = projects[pid]
        if operation == "source" and len(parts) == 6:
            with session.lock:
                reference = session.references.get((pid, identifier))
            if not reference:
                raise Unavailable("资料版本已变化，请返回列表重新选择")
            content = source_content(session.call, reference)
            response = {"format": "text", "content": content}
            if reference[0] == "generated":
                response["outline"] = design_outline(content)
            return self.respond(200, response)
        if operation in {"handoff", "media"}:
            intent = handoff(session.call, record, identifier)
            if operation == "handoff" and len(parts) == 6:
                return self.respond(200, handoff_content(intent, f"/api/live/media/{pid}/{identifier}/"))
            if operation == "media" and len(parts) == 7:
                attachment = next((row for row in intent.get("media", []) if row["media_id"] == parts[6]), None)
                if attachment:
                    return self.media(session, identifier, attachment)
        return self.respond(404, {})

    def media(self, session, handoff_id, attachment):
        size = attachment["size_bytes"]
        mime = MEDIA_TYPES.get(Path(attachment["file_name"]).suffix.lower())
        if not mime or not 0 < size <= 256 * 1024 * 1024:
            raise Unavailable("附件格式或大小不支持")
        upstream, connection = post(session.config, "/work-intents/media-download",
                                    {"handoff_id": handoff_id, "media_id": attachment["media_id"]},
                                    session=session.grant, binary=True)
        with tempfile.TemporaryFile() as output:
            try:
                if int(upstream.getheader("Content-Length", "0")) != size:
                    raise Unavailable("附件大小与交接记录不一致")
                digest = hashlib.sha256()
                deadline = time.monotonic() + 120
                while output.tell() < size:
                    if time.monotonic() > deadline:
                        raise Unavailable("附件读取超时")
                    chunk = upstream.read(min(size - output.tell(), 1024 * 1024))
                    if not chunk:
                        break
                    digest.update(chunk)
                    output.write(chunk)
                if output.tell() != size or digest.hexdigest() != attachment["media_id"]:
                    raise Unavailable("附件完整性校验失败")
            finally:
                connection.close()
            first, last = 0, size - 1
            partial = self.headers.get("Range", "") if mime.startswith("video/") else ""
            if partial:
                match = re.fullmatch(r"bytes=(\d{0,16})-(\d{0,16})", partial)
                start, end = match.groups() if match else ("", "")
                first = int(start) if start else max(0, size - int(end or 0))
                last = min(size - 1, int(end)) if start and end else size - 1
                if first > last:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
            output.seek(first)
            self.send_response(206 if partial else 200)
            if mime.startswith("video/"):
                self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(last - first + 1))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
            self.end_headers()
            while chunk := output.read(min(last - output.tell() + 1, 1024 * 1024)):
                self.wfile.write(chunk)

    def read_json_body(self, max_bytes=16384):
        length = int(self.headers.get("Content-Length", 0))
        if not 1 <= length <= max_bytes:
            raise ValueError("invalid_body_length")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError("invalid_body_object")
        return body

    def resolve_session_resource_id(self, session, project_id, item_id, explicit_resource_id=""):
        if explicit_resource_id:
            return str(explicit_resource_id).strip()
        with session.lock:
            ref = session.references.get((project_id, item_id))
        if not ref:
            return ""
        kind, selector, _ = ref
        if kind == "method":
            return str(selector.get("canonical_resource_id") or "")
        return str(
            selector.get("resource_id")
            or selector.get("canonical_view_id")
            or selector.get("canonical_resource_id")
            or ""
        )

    def handle_live_mutation(self, path, session):
        body = self.read_json_body()
        if path == "/api/live/inbox/ack":
            handoff_id = str(body.get("handoff_id") or "").strip()
            status = str(body.get("status") or "acknowledged").strip().lower()
            note = str(body.get("note") or "").strip()
            if not handoff_id or status not in {"pending", "acknowledged", "resolved"}:
                return self.respond(400, {"error": "无效的收件箱状态请求"})
            result = session.call(
                "/web/inbox/status",
                {"handoff_id": handoff_id, "status": status, "note": note},
            )
            return self.respond(200, result)
        if path == "/api/live/inbox/launch-cli":
            handoff_id = str(body.get("handoff_id") or "").strip()
            agent = str(body.get("agent") or "codex").strip().lower()
            auto_reply = body.get("auto_reply", False)
            if not handoff_id or agent not in {"codex", "antigravity", "claude-code", "codemaker"} or not isinstance(auto_reply, bool):
                return self.respond(400, {"error": "无效的 CLI 启动请求"})
            result = session.call(
                "/web/inbox/launch-cli",
                {"handoff_id": handoff_id, "agent": agent, "auto_reply": auto_reply},
            )
            st = str(result.get("status") or "")
            if st == "owner_offline":
                return self.respond(
                    503,
                    {
                        **result,
                        "error": "未检测到你本机在线的 shared-context 插件端，请先启动本机插件或点击「复制启动指令」",
                    },
                )
            if st == "forbidden":
                return self.respond(
                    403,
                    {
                        **result,
                        "error": str(result.get("hint") or "未开启本机远程 CLI 交互权限，请先开启或点击「复制启动指令」"),
                    },
                )
            if st == "invalid_request":
                return self.respond(
                    400,
                    {
                        **result,
                        "error": str(result.get("hint") or result.get("reason") or "当前记录不支持启动 CLI"),
                    },
                )
            return self.respond(200, result)
        if path == "/api/live/feedback":
            pid = str(body.get("project_id") or "").strip()
            item_id = str(body.get("item_id") or "").strip()
            resource_id = self.resolve_session_resource_id(
                session, pid, item_id, str(body.get("resource_id") or "")
            )
            if not resource_id:
                return self.respond(400, {"error": "资源标识缺失或已过期，请刷新后重试"})
            payload = {"resource_id": resource_id}
            for field in ("vote", "note", "archived", "pinned", "summary_override"):
                if field in body and body[field] is not None:
                    payload[field] = body[field]
            return self.respond(200, session.call("/web/feedback", payload))
        if path == "/api/live/design/action":
            pid = str(body.get("project_id") or "").strip()
            item_id = str(body.get("item_id") or "").strip()
            resource_id = self.resolve_session_resource_id(
                session, pid, item_id, str(body.get("resource_id") or "")
            )
            action = str(body.get("action") or "").strip().lower()
            if not resource_id or action not in {"archive", "unarchive", "pin", "unpin", "edit_summary"}:
                return self.respond(400, {"error": "无效的设计治理操作"})
            payload = {"resource_id": resource_id, "action": action}
            if "summary" in body and body["summary"] is not None:
                payload["summary"] = str(body["summary"])
            return self.respond(200, session.call("/web/design/action", payload))
        if path == "/api/live/methods/action":
            pid = str(body.get("project_id") or "").strip()
            item_id = str(body.get("item_id") or "").strip()
            with session.lock:
                reference = session.references.get((pid, item_id))
            if not reference or reference[0] != "method":
                return self.respond(409, {"error": "方法卡片已过期，请刷新列表"})
            selector = reference[1]
            if body.get("canonical_resource_id") and body["canonical_resource_id"] != selector["canonical_resource_id"]:
                return self.respond(409, {"error": "方法卡片已变更，请刷新列表"})
            action = str(body.get("action") or "").strip().lower()
            if action not in {"confirm", "revoke"}:
                return self.respond(400, {"error": "无效的个人方法操作"})
            return self.respond(
                200,
                session.call(
                    "/web/methods/action",
                    {**selector, "action": action},
                ),
            )
        if path == "/api/live/changes/mutate":
            action = str(body.get("action") or "").strip().lower()
            if action not in {"remove_file", "add_file", "clear_repo", "restore_suppressed"}:
                return self.respond(400, {"error": "无效的改动文件操作"})
            payload = {"action": action}
            if action == "add_file":
                projects = authorized_projects(session.call)
                pid = str(body.get("project_id") or "").strip()
                if not pid or pid not in projects:
                    return self.respond(404, {"error": "项目已不可访问，请重新选择"})
                record = projects[pid]
                payload["project_id"] = record["project_id"]
                ws_list = list(record.get("workspace_ids") or [])
                payload["workspace_id"] = ws_list[0] if ws_list else record["project_id"]
                for key in ("repo_key", "repo_name", "repo_root", "origin_url", "branch", "rel_path", "change_kind"):
                    if key in body and body[key] is not None:
                        payload[key] = str(body[key])
                if isinstance(body.get("rel_paths"), list):
                    payload["rel_paths"] = [str(item) for item in body["rel_paths"][:50]]
            else:
                for key in ("repo_key", "rel_path"):
                    if key in body and body[key] is not None:
                        payload[key] = str(body[key])
            return self.respond(200, session.call("/web/conflicts/files/mutate", payload))
        return self.respond(404, {})

    def do_GET(self):
        try:
            self.handle_api()
        except LoginRequired:
            self.respond(401, {"error": "登录码或会话已失效，请重新登录"}, cookie="")
        except Forbidden as error:
            self.respond(403, {"error": str(error)})
        except LoginThrottled:
            self.respond(429, {"error": "尝试次数过多，请稍后再试"})
        except Unavailable as error:
            self.respond(503, {"error": str(error)})
        except (KeyError, ValueError, TypeError, http.client.HTTPException, OSError):
            self.respond(502, {"error": "请求未完成，请检查中央服状态后重试"})

    do_POST = do_GET


def make_server(config, host="127.0.0.1", port=18767, *, cert=None, private_key=None, trial_subnet=None):
    address = ipaddress.ip_address(host)
    trial = ipaddress.ip_network(trial_subnet) if trial_subnet else None
    if trial and (not trial.is_private or address not in trial or trial.prefixlen < 16 or address.is_unspecified):
        raise ValueError("联调网段须为包含当前内网地址的私有子网")
    if not address.is_loopback and not (cert and private_key) and not trial:
        raise ValueError("请为局域网访问配置 HTTPS 证书和私钥")
    trial_box = None
    if trial and not cert:
        if __package__:
            from .trial_box import TrialBox
        else:
            from trial_box import TrialBox
        trial_box = TrialBox()
    server = ThreadingHTTPServer((host, port), LiveHandler)
    server.trial_box = trial_box
    server.secure = bool(cert)
    server.trial = trial
    server.lifetime = 900 if trial else 3600
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, private_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    server.sessions = {}
    server.lock = threading.Lock()
    server.config = {"central": config["central"]}
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18767)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--trial-subnet", help="仅限临时内网联调，使用 15 分钟的来源地址绑定会话")
    args = parser.parse_args()
    with make_server(local_config(args.home), args.host, args.port, cert=args.cert, private_key=args.key,
                     trial_subnet=args.trial_subnet) as server:
        print(f"Shared Context (live) {'https' if server.secure else 'http'}://{args.host}:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
