"""Self-service help, local diagnostics, and controlled local maintenance for MCP v2.

Solves three real user/AI friction points while preserving strict safety boundaries:
1. Capability discovery ("what can shared-context do and how do I use it?")
2. Transparent local state & cache map (paths + permission levels + redacted health/logs)
3. Safe local cache clear and two-step confirmed account switch / local reset
   (eliminating file-lock failures when a colleague registered the wrong user_id,
   while strictly protecting API keys, local policies, business repos, and central broker).
"""

from __future__ import annotations

from pathlib import Path
import re
import shutil
from typing import Any, Callable, Mapping

from ..contracts.identity import USER_ID_FORMAT, normalize_user_id, validate_user_id
from ..contracts.paths import ContextPaths
from ..contracts.playbooks import scrub_sensitive_text
from ..maintenance import cleanup_plan, execute_cleanup, reject_link
from ..service_manager import service_status, start_service


_LOG_SECRET_PATTERNS = (
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password|authorization)\s*[:=]\s*[\"']?)[^\s\"',;}]{6,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
)


def _redact_log_line(line: str) -> str:
    text = scrub_sensitive_text(str(line or ""))
    for pat in _LOG_SECRET_PATTERNS:
        if pat.groups >= 1:
            text = pat.sub(r"\1<redacted>", text)
        else:
            text = pat.sub("<redacted>", text)
    return text[:400]


def _path_size_bytes(path: Path, *, max_files: int = 400) -> int:
    try:
        if not path.exists():
            return 0
        if path.is_file():
            return int(path.stat().st_size)
        if path.is_dir():
            total = 0
            count = 0
            for child in path.rglob("*"):
                count += 1
                if count > max_files:
                    break
                try:
                    if child.is_file() and not child.is_symlink():
                        total += int(child.stat().st_size)
                except OSError:
                    continue
            return total
    except OSError:
        return 0
    return 0


def _tail_redacted_log(path: Path, lines: int = 40) -> list[str]:
    limit = max(0, min(120, int(lines or 40)))
    if limit <= 0 or not path.is_file():
        return []
    try:
        raw = path.read_bytes()
        if len(raw) > 256 * 1024:
            raw = raw[-256 * 1024 :]
        decoded = raw.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [_redact_log_line(line) for line in decoded[-limit:]]


def _safe_identity_summary(sidecar: Any) -> dict[str, Any]:
    identity = sidecar.state.get_identity()
    if identity is None:
        return {
            "registered": False,
            "user_id": "",
            "display_name": "",
            "job_title": "",
            "team_id": "",
            "device_id_hint": "",
        }
    dev = str(getattr(identity, "local_device_id", "") or "")
    return {
        "registered": True,
        "user_id": str(identity.user_id),
        "display_name": str(getattr(identity, "display_name", "") or ""),
        "job_title": str(getattr(identity, "job_title", "") or ""),
        "team_id": str(getattr(identity, "team_id", "") or ""),
        "device_id_hint": (dev[:10] + "...") if len(dev) > 10 else dev,
    }


def _safe_policies_summary(sidecar: Any) -> dict[str, Any]:
    try:
        policies = sidecar.state.get_policies()
    except Exception:
        return {}
    return {
        "share_enabled": bool(getattr(policies, "share_enabled", False)),
        "upload_enabled": bool(getattr(policies, "upload_enabled", False)),
        "distill_enabled": bool(getattr(policies, "distill_enabled", False)),
        "team_broker_enabled": bool(getattr(policies, "team_broker_enabled", False)),
        "remote_agent_interaction_enabled": bool(
            getattr(policies, "remote_agent_interaction_enabled", False)
        ),
    }


def _workspace_summary(sidecar: Any, workspace_path: str) -> dict[str, Any]:
    try:
        probe = sidecar.probe_workspace(workspace_path)
    except Exception:
        probe = {"status": "unknown", "workspace_root": str(Path(workspace_path or ".").resolve())}
    ws_root = str(probe.get("workspace_root") or "")
    record = None
    if ws_root:
        try:
            record = sidecar.state.find_workspace(workspace_path=Path(ws_root), exact=False)
        except Exception:
            record = None
    all_ws = []
    try:
        all_ws = list(sidecar.state.list_workspaces())
    except Exception:
        all_ws = []
    enabled_count = sum(1 for item in all_ws if getattr(item, "enabled", False))
    return {
        "workspace_root": ws_root,
        "enabled": bool(record and getattr(record, "enabled", False)),
        "workspace_id": str(getattr(record, "workspace_id", "") or ""),
        "project_id": str(getattr(record, "project_id", "") or ""),
        "total_enabled_workspaces": enabled_count,
    }


def _capabilities_catalog() -> list[dict[str, Any]]:
    return [
        {
            "id": "project_rules",
            "title": "项目规则与技能共享",
            "summary": "自动按需召回团队规范、AGENTS/CLAUDE 规则与项目 Skills，本地源码默认不上传。",
            "examples": ["帮我按项目规范实现这个接口", "加载当前项目的战斗开发规则"],
            "slash_prompt": "/shared-context:help",
            "tool": "consult_context",
        },
        {
            "id": "design_history",
            "title": "设计演进追溯",
            "summary": "查询功能方案为什么这样设计、改过哪些版本与取舍原因，避免重复踩坑或回退。",
            "examples": ["技能冷却方案之前为什么改成走 Buff 表？"],
            "slash_prompt": "/shared-context:brief",
            "tool": "consult_context",
        },
        {
            "id": "team_playbooks",
            "title": "团队工作流手册（Playbooks）",
            "summary": "跨成员复用同事跑通的 Skill 组合、Unity/MCP 工具链、导表与提交前 Review 流程（无需记同事工号）。",
            "examples": ["团队里有没有现成的战斗导表验证流程？", "用张三的评审方法检查我这份方案"],
            "slash_prompt": "/shared-context:workflows / /shared-context:roleplay",
            "tool": "consult_context / manage_my_methods",
        },
        {
            "id": "module_brief",
            "title": "模块一页接手简报",
            "summary": "一键聚合指定模块的必守规则、设计演进与同事实战流程，适合接手陌生模块或新人上手。",
            "examples": ["生成支付模块的接手简报"],
            "slash_prompt": "/shared-context:brief",
            "tool": "get_module_brief",
        },
        {
            "id": "conflict_review",
            "title": "提前撞车与 Excel 秒级预审",
            "summary": "不提交代码也能查此刻谁在改同一批代码或 Excel 配置表，并一键打包 Diff / 查表预审。",
            "examples": ["检查我当前改动有没有和同事撞车"],
            "slash_prompt": "/shared-context:conflict",
            "tool": "review_conflicts",
        },
        {
            "id": "work_handoff",
            "title": "零提交变更包与跨端 AI 交接",
            "summary": "把未提交代码 Diff、Excel 变更或 Bug 诊断打包投递给同事收件箱，对方可一键唤起 AI 接力。",
            "examples": ["把我刚才的改动打包交接给李四审阅", "查看交给我的协作单"],
            "slash_prompt": "/shared-context:handoff",
            "tool": "handoff_work_intent / inbox_work_intents",
        },
    ]


def _slash_shortcuts() -> list[dict[str, str]]:
    return [
        {"command": "/shared-context:help", "label": "能力说明、状态自检与换号排障"},
        {"command": "/shared-context:brief", "label": "一键生成模块接手简报"},
        {"command": "/shared-context:roleplay", "label": "请某位同事分身审方案 / 给建议"},
        {"command": "/shared-context:workflows", "label": "找团队现成实战工作流照着做"},
        {"command": "/shared-context:conflict", "label": "提前撞车预审（代码 & Excel 表）"},
        {"command": "/shared-context:handoff", "label": "打包未提交改动交接给同事"},
    ]


def _troubleshooting_runbooks() -> list[dict[str, Any]]:
    return [
        {
            "id": "switch_account",
            "symptom": "工号注册错了 / 想更换绑定账号",
            "cause": "本机 identity.json 与 device.json 强绑定，不能直接覆盖写入；后台 Sidecar 也持有文件锁。",
            "solution": "先调用 shared_context_help(action='switch_account', new_user_id='<新工号>', new_display_name='<姓名>', new_job_title='<岗位>') 获取清理预览与 plan_digest，经用户确认后传入 confirmed_by_user=True + plan_digest 自动完成停服→清理→重启→绑定新号（保留 API Key 与本地策略）。",
        },
        {
            "id": "endpoint_revoked",
            "symptom": "提示本机设备凭据已在中央服被撤销或重置",
            "cause": "中央服管理员吊销了旧设备凭据或重置了设备登记。",
            "solution": "调用 shared_context_help(action='reset_local_state') 获取 plan_digest，经用户确认后重调重置本地身份与设备凭据，再重新登记工号。",
        },
        {
            "id": "stale_cache",
            "symptom": "搜索结果陈旧 / Hook 似乎被误暂停 / 本地临时缓存异常",
            "cause": "本地搜索缓存或 runtime/hook-gate 窗口暂停态残留。",
            "solution": "直接调用 shared_context_help(action='clear_cache') 无损清空派生缓存（不注销账号、不停服）。",
        },
        {
            "id": "workspace_not_enabled",
            "symptom": "提示当前项目未启用共享，查不到本项目沉淀",
            "cause": "当前工作目录尚未在 workspaces.json 登记启用。",
            "solution": "询问用户确认后调用 shared_context_setup(action='enable_workspace', workspace_path='<项目路径>', confirmed_by_user=True)。",
        },
        {
            "id": "service_down_or_log_check",
            "symptom": "后台同步不更新或连接中央服异常",
            "cause": "本机 Sidecar 进程未运行或网络不可达中央 Broker。",
            "solution": "调用 shared_context_help(action='diagnose') 查看 runtime_health 与脱敏 sidecar.log 尾部，或在共享上下文桌面工作台「服务与状态」页一键重启 Sidecar。",
        },
    ]


def build_help_overview(
    sidecar: Any,
    *,
    workspace_path: str = ".",
    topic: str = "all",
) -> dict[str, Any]:
    """Return human+AI capability guide, slash shortcuts, and personalized next steps."""

    identity = _safe_identity_summary(sidecar)
    workspace = _workspace_summary(sidecar, workspace_path)
    policies = _safe_policies_summary(sidecar)
    clean_topic = str(topic or "all").strip().casefold()

    recommended: list[str] = []
    if not identity["registered"]:
        recommended.append(
            f"尚未绑定工号：直接告诉我你的工号（格式 {USER_ID_FORMAT}）、姓名和岗位，我帮你一键初始化。"
        )
    elif not workspace["enabled"]:
        recommended.append("当前目录尚未开启共享：直接说「共享当前项目」，即可接入团队规则、设计演进与工作流。")
    else:
        recommended.extend(
            [
                "试试说：「生成 <模块名> 的接手简报」—— 聚合规则、设计演进与同事经验",
                "试试说：「检查我当前改动有没有和同事撞车」—— 提前发现代码与 Excel 冲突",
                "试试说：「按团队工作流帮我做 <任务>」或敲 `/` 选择共享上下文快捷命令",
            ]
        )

    ledger_summary: dict[str, Any] = {}
    ledger = getattr(sidecar, "value_ledger", None)
    if ledger is not None:
        try:
            ledger_summary = ledger.summary(days=7)
        except Exception:
            ledger_summary = {}

    result: dict[str, Any] = {
        "status": "ok",
        "topic": clean_topic or "all",
        "product_summary": (
            "shared-context 是面向 AI 辅助研发团队的共享上下文协作插件："
            "默认不上传本地源码，按权限自动为你的 AI 注入团队规则、设计演进、同事实战工作流、冲突预审与跨端交接。"
        ),
        "current_status": {
            "identity": identity,
            "workspace": workspace,
            "policies": policies,
            "recent_7d_usage": ledger_summary.get("totals", {}),
        },
        "recommended_first_steps": recommended,
        "self_service_actions": [
            "查询详细本机目录/缓存/日志诊断：shared_context_help(action='diagnose')",
            "无损清理本地搜索与 Hook 缓存：shared_context_help(action='clear_cache')",
            "工号填错安全换号（保留 API Key 与策略）：shared_context_help(action='switch_account', new_user_id='gz####')",
        ],
    }
    if clean_topic in {"all", "capabilities", ""}:
        result["capabilities"] = _capabilities_catalog()
    if clean_topic in {"all", "shortcuts", "capabilities", ""}:
        result["slash_shortcuts"] = _slash_shortcuts()
    if clean_topic in {"paths", "troubleshooting"}:
        diag = build_help_diagnose(sidecar, workspace_path=workspace_path, log_lines=20)
        result["local_paths"] = diag["local_paths"]
        result["ai_local_access_policy"] = diag["ai_local_access_policy"]
        result["runbooks"] = diag["runbooks"]
    return result


def build_help_diagnose(
    sidecar: Any,
    *,
    workspace_path: str = ".",
    log_lines: int = 40,
) -> dict[str, Any]:
    """Expose transparent, permission-labeled local paths, redacted health, and runbooks."""

    paths: ContextPaths = sidecar.paths
    sidecar_log = paths.logs / "services" / "sidecar.log"
    hook_gate_dir = paths.runtime / "hook-gate"
    sync_status_file = paths.runtime / "governance-sync" / "last-sync.json"
    value_ledger_file = paths.runtime / "value-ledger.json"

    def _entry(path: Path, permission: str, note: str, *, include_size: bool = True) -> dict[str, Any]:
        exists = path.exists()
        return {
            "path": str(path),
            "exists": exists,
            "size_bytes": _path_size_bytes(path) if (exists and include_size) else 0,
            "permission": permission,
            "note": note,
        }

    local_paths = {
        "state_home": _entry(paths.root, "info", "本机成员状态与缓存根目录（SHARED_CONTEXT_HOME）。", include_size=False),
        "identity_file": _entry(
            paths.identity,
            "managed_reset",
            "当前绑定的工号/姓名/岗位与设备 ID；换号请调 shared_context_help(action='switch_account')，勿单独手删。",
        ),
        "device_file": _entry(
            paths.device,
            "managed_reset_secret",
            "设备凭证与密钥文件（严禁向用户打印原文）；换号/重置时自动随 identity.json 同步重建。",
        ),
        "workspaces_file": _entry(
            paths.workspaces,
            "read_only",
            "本机已启用或已忽略的工作区登记清单，AI 可直接只读排查。",
        ),
        "policies_file": _entry(
            paths.policies,
            "read_only",
            "本机共享/上传/蒸馏等个人权限设置；修改请走 shared_context_setup(action='set_permissions')。",
        ),
        "config_file": _entry(
            paths.config,
            "read_only",
            "本机运行时非密钥配置，AI 可直接只读查看。",
        ),
        "cache_dir": _entry(
            paths.cache,
            "safe_clear",
            "本地搜索缓存与变更包临时解包目录；可随时用 shared_context_help(action='clear_cache') 无损清理。",
        ),
        "hook_gate_dir": _entry(
            hook_gate_dir,
            "safe_clear",
            "各对话窗口的 Hook 暂停/恢复状态文件；可随时经 clear_cache 清理以解除误暂停。",
        ),
        "governance_sync_status": _entry(
            sync_status_file,
            "read_only",
            "最近一次后台同步状态与回执 JSON，AI 可直接读取排查同步问题。",
        ),
        "value_ledger": _entry(
            value_ledger_file,
            "read_only",
            "本机 30 天共享上下文召回/冲突拦截统计账本（已脱敏）。",
        ),
        "sidecar_log": _entry(
            sidecar_log,
            "read_only",
            "本机 Sidecar 运行日志，AI 可直接只读排查错误。",
        ),
        "env_secrets": {
            "path": str(paths.root / "member.env"),
            "exists": (paths.root / "member.env").is_file(),
            "size_bytes": 0,
            "permission": "forbidden",
            "note": "含个人 API Key 等敏感凭据：严禁读取、打印或删改。",
        },
        "team_broker_dir": {
            "path": str(paths.team_root),
            "exists": paths.team_root.exists(),
            "size_bytes": 0,
            "permission": "forbidden_central",
            "note": "中央服目录（仅主机本机存在）：严禁由 AI 通过本工具或 Shell 删改。",
        },
    }

    try:
        svc = service_status("sidecar", paths.root, paths.team_root)
    except Exception as exc:
        svc = {"status": "unknown", "error": type(exc).__name__}

    return {
        "status": "ok",
        "identity": _safe_identity_summary(sidecar),
        "workspace": _workspace_summary(sidecar, workspace_path),
        "policies": _safe_policies_summary(sidecar),
        "local_paths": local_paths,
        "ai_local_access_policy": {
            "may_read_directly": [
                "workspaces_file",
                "policies_file",
                "config_file",
                "governance_sync_status",
                "value_ledger",
                "sidecar_log",
                "cache_dir",
                "hook_gate_dir",
            ],
            "must_use_help_tool_for_mutations": [
                "clear_cache（无损清理 cache_dir 与 hook_gate_dir）",
                "switch_account（两步确认安全换号：停服→清理→重启→绑新号）",
                "reset_local_state（两步确认本地重置：解决设备被吊销或本地库异常）",
            ],
            "strictly_forbidden": [
                "禁止读取或回显 member.env / device.json 秘钥 / sidecar-auth Token",
                "禁止修改或删除 team_broker_dir（中央服数据）",
                "禁止在未停 Sidecar 时直接手删 identity.json 或 SQLite 文件",
            ],
        },
        "runtime_health": {
            "sidecar_service": {
                "status": str(svc.get("status") or "unknown"),
                "pid": svc.get("pid"),
                "port": svc.get("port"),
            },
            "cache_bytes": local_paths["cache_dir"]["size_bytes"] + local_paths["hook_gate_dir"]["size_bytes"],
            "recent_sidecar_log_tail": _tail_redacted_log(sidecar_log, lines=log_lines),
        },
        "runbooks": _troubleshooting_runbooks(),
    }


def _safe_remove_tree_contents(root: Path, target: Path, team_root: Path) -> tuple[bool, int]:
    """Delete target safely only when strictly inside root and disjoint from team_root."""

    reject_link(target)
    resolved_root = root.resolve()
    resolved_team = team_root.resolve()
    resolved_target = target.resolve()
    if (
        resolved_target == resolved_root
        or not resolved_target.is_relative_to(resolved_root)
        or resolved_target == resolved_team
        or resolved_team.is_relative_to(resolved_target)
    ):
        raise ValueError("unsafe_cache_clear_target")
    if not target.exists():
        return False, 0
    freed = _path_size_bytes(target)
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return True, freed


def clear_local_caches(
    sidecar: Any,
    *,
    dry_run: bool = False,
    session_store: Any = None,
) -> dict[str, Any]:
    """Safely clear pure derived local caches without logging out or stopping Sidecar."""

    paths: ContextPaths = sidecar.paths
    targets = [paths.cache, paths.runtime / "hook-gate"]
    planned: list[dict[str, Any]] = []
    total_bytes = 0
    for target in targets:
        size = _path_size_bytes(target)
        total_bytes += size
        planned.append(
            {
                "path": str(target),
                "exists": target.exists(),
                "size_bytes": size,
            }
        )
    if dry_run:
        return {
            "status": "ok",
            "dry_run": True,
            "targets": planned,
            "estimated_freed_bytes": total_bytes,
            "preserved": ["identity", "device", "workspaces", "policies", "api_keys", "central_data"],
        }

    cleared: list[str] = []
    freed_bytes = 0
    errors: list[str] = []
    for target in targets:
        try:
            removed, freed = _safe_remove_tree_contents(paths.root, target, paths.team_root)
            if removed:
                cleared.append(str(target))
                freed_bytes += freed
        except (OSError, ValueError) as exc:
            errors.append(f"{target.name}:{type(exc).__name__}")
    # Recreate empty cache dir so subsequent cache writes succeed cleanly.
    try:
        paths.cache.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    # Reset in-process session tickets and search cache if present.
    if session_store is not None and hasattr(session_store, "clear_all"):
        try:
            session_store.clear_all()
        except Exception:
            pass
    for attr in ("search_cache", "_search_cache"):
        cache_obj = getattr(sidecar, attr, None)
        if cache_obj is not None and hasattr(cache_obj, "clear"):
            try:
                cache_obj.clear()
            except Exception:
                pass
    return {
        "status": "ok" if not errors else "partial",
        "cleared_paths": cleared,
        "freed_bytes": freed_bytes,
        "errors": errors,
        "preserved": ["identity", "device", "workspaces", "policies", "api_keys", "central_data"],
        "ai_message": (
            f"已无损清理本机派生缓存（释放约 {freed_bytes} 字节），账号、已共享工作区与 API Key 均完整保留。"
        ),
    }


def switch_or_reset_local_account(
    sidecar: Any,
    *,
    mode: str,
    workspace_path: str = ".",
    new_user_id: str = "",
    new_display_name: str = "",
    new_job_title: str = "",
    new_team_id: str = "",
    reenable_workspace: bool = True,
    restart_sidecar: bool = True,
    confirmed_by_user: bool = False,
    plan_digest: str = "",
    on_reset_complete: Callable[[], None] | None = None,
    sidecar_reloader: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Two-step confirmed local identity reset or atomic account switch."""

    if mode not in {"switch_account", "reset_local_state"}:
        return {"status": "invalid_request", "reason": f"invalid_reset_mode:{mode}"}

    cleaned_new_uid = str(new_user_id or "").strip()
    if mode == "switch_account" and cleaned_new_uid:
        try:
            cleaned_new_uid = validate_user_id(cleaned_new_uid)
        except ValueError as exc:
            return {
                "status": "invalid_request",
                "reason": str(exc),
                "expected_format": USER_ID_FORMAT,
                "ai_message": f"新工号格式不正确（应为 {USER_ID_FORMAT}，如 gz10001），未执行任何清理。",
            }

    paths: ContextPaths = sidecar.paths
    current_identity = _safe_identity_summary(sidecar)
    current_ws = _workspace_summary(sidecar, workspace_path)

    # Guard: if switching to the exact same user_id already bound, no reset needed!
    if (
        mode == "switch_account"
        and cleaned_new_uid
        and current_identity["registered"]
        and normalize_user_id(current_identity["user_id"]) == cleaned_new_uid
    ):
        return {
            "status": "ok",
            "already_bound": True,
            "identity": current_identity,
            "ai_message": (
                f"本机当前已绑定工号 {cleaned_new_uid}，无需重置清理。"
                "如需仅修改姓名或岗位，请调用 shared_context_setup(action='setup_identity')。"
            ),
        }

    plan = cleanup_plan(paths, "local")
    expected_digest = str(plan.get("plan_digest") or "")

    if not confirmed_by_user or not plan_digest or str(plan_digest).strip() != expected_digest:
        action_label = (
            f"切换本机账号（{current_identity['user_id'] or '未登记'} → {cleaned_new_uid or '待输入新工号'}）"
            if mode == "switch_account"
            else "重置本机 shared-context 身份与本地缓存"
        )
        return {
            "status": "confirmation_required",
            "mode": mode,
            "current_identity": current_identity,
            "new_user_id": cleaned_new_uid,
            "workspace_was_enabled": current_ws["enabled"],
            "plan_digest": expected_digest,
            "will_clear": list(plan.get("clears") or []),
            "will_preserve": list(plan.get("preserved") or []),
            "stops_services": list(plan.get("stops_services") or []),
            "ai_message": (
                f"即将执行：{action_label}。"
                "此操作会短暂停止本机 Sidecar 并清理本机身份（identity.json）、设备凭证（device.json）、"
                "本地工作区登记与派生缓存，但会完整保留你的 API Key、个人权限策略、业务仓库源码和中央服数据。"
                "请先向用户确认一次；用户同意后，带 confirmed_by_user=True 和上述 plan_digest 再次调用本工具。"
            ),
        }

    was_enabled = bool(current_ws["enabled"])
    # Best-effort clear old conflict presence before dropping credentials.
    coordinator = getattr(sidecar, "conflicts", None) or getattr(sidecar, "conflict_coordinator", None)
    if coordinator is not None:
        clear_fn = getattr(coordinator, "clear_all_presence", None) or getattr(coordinator, "clear_all", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                pass

    cleanup_result = execute_cleanup(
        paths,
        "local",
        expected_digest=expected_digest,
        confirmed=True,
    )
    if cleanup_result.get("status") != "ok":
        return {
            **cleanup_result,
            "mode": mode,
            "ai_message": (
                f"清理未能完成（原因：{cleanup_result.get('reason', 'unknown')}）。"
                "请检查是否有残留进程占用文件，或在桌面工作台「服务与状态」先停止 Sidecar 后重试。"
            ),
        }

    # Drop cached in-process sidecar/session state so current MCP session reloads cleanly.
    if callable(on_reset_complete):
        try:
            on_reset_complete()
        except Exception:
            pass

    sidecar_restart_result: dict[str, Any] = {"status": "skipped"}
    if restart_sidecar:
        try:
            sidecar_restart_result = start_service(
                "sidecar",
                home=paths.root,
                team_home=paths.team_root,
            )
        except Exception as exc:
            sidecar_restart_result = {
                "status": "start_failed",
                "reason": f"{type(exc).__name__}:{exc}",
            }

    setup_result: dict[str, Any] | None = None
    workspace_result: dict[str, Any] | None = None
    if mode == "switch_account" and cleaned_new_uid and callable(sidecar_reloader):
        fresh_sc = sidecar_reloader()
        setup_result = fresh_sc.setup_identity(
            user_id=cleaned_new_uid,
            display_name=new_display_name,
            team_id=new_team_id,
            job_title=new_job_title,
        )
        if (
            reenable_workspace
            and was_enabled
            and isinstance(setup_result, Mapping)
            and setup_result.get("status") in {"ready", "partial"}
        ):
            workspace_result = fresh_sc.setup_workspace(
                workspace_path=workspace_path,
                confirmed_by_user=True,
            )

    if mode == "switch_account" and setup_result is not None:
        if setup_result.get("status") in {"ready", "partial"}:
            msg = f"已完成本机账号切换，当前已绑定新工号 {cleaned_new_uid}（API Key 与本地策略已保留）。"
            if workspace_result and workspace_result.get("status") in {"ok", "ready", "partial"}:
                msg += "当前项目共享也已自动重新启用。"
        elif setup_result.get("status") == "needs_user_confirmation":
            msg = (
                f"旧本机身份已安全清空。检测到新工号 {cleaned_new_uid} 在中央服已有其他设备登记，"
                "请向用户确认是否多设备共用该工号，确认后调用 shared_context_setup("
                "action='setup_identity', user_id=..., options={'confirm_shared_user_id': True}) 即可完成。"
            )
        else:
            msg = (
                f"旧本机身份已安全清空，但自动注册新工号 {cleaned_new_uid} 返回状态 "
                f"{setup_result.get('status')}（{setup_result.get('reason', '')}），请按提示补充信息后调用 shared_context_setup。"
            )
    else:
        msg = (
            "本机身份与派生缓存已安全重置（API Key、本地策略与中央服数据已完整保留）。"
            "现在可以直接提供工号、姓名与岗位调用 shared_context_setup 完成重新绑定。"
        )

    return {
        "status": "ok",
        "mode": mode,
        "cleanup": {
            "removed_count": len(cleanup_result.get("removed_paths") or []),
            "preserved": list(cleanup_result.get("preserved") or []),
        },
        "sidecar_restart": {
            "status": str(sidecar_restart_result.get("status") or "unknown"),
        },
        **({"setup_result": setup_result} if setup_result is not None else {}),
        **({"workspace_result": workspace_result} if workspace_result is not None else {}),
        "ai_message": msg,
    }
