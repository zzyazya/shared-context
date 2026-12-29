from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ..agent_identity import canonical_agent_name
from ..contracts.models import Identity, WorkspaceRecord
from ..contracts.utils import now_iso, sha256_text, stable_id, utf8_safe_text
from .antigravity_transcript import (
    antigravity_turn,
    antigravity_turn_artifact_observations,
)
from .artifact_provenance import transcript_artifact_observations
from .conversation_attribution import is_quoted_or_forwarded_text
from .conversation_identity import native_transcript_ref_id
from .state import LocalState


INBOX_SCHEMA_VERSION = "conversation_inbox.v3"
INBOX_RETENTION_DAYS = 14
INBOX_TEXT_LIMIT = 12000
INBOX_RETENTION_SECONDS = INBOX_RETENTION_DAYS * 24 * 60 * 60
HOOK_INPUT_ORIGINS = frozenset(
    {
        "user_authored",
        "product_internal",
        "system_injected",
        "connector_generated",
        "agent_generated",
    }
)


class ConversationInbox:
    """Local hook-captured conversation deltas. Raw text never enters ContextEvent or audit."""

    def __init__(self, state: LocalState):
        self.state = state
        self.store = state.store
        self.root = state.paths.conversation_inbox
        self.index_path = state.paths.conversation_inbox_index

    @staticmethod
    def _empty_index() -> dict[str, Any]:
        return {
            "schema_version": INBOX_SCHEMA_VERSION,
            "windows": {},
            "next_retention_due_epoch": 0,
        }

    def _read_index(self) -> dict[str, Any]:
        data = self.store.read_json(self.index_path, self._empty_index())
        if data.get("schema_version") != INBOX_SCHEMA_VERSION:
            raise RuntimeError("conversation_inbox_schema_reset_required")
        if not isinstance(data.get("windows"), dict):
            raise RuntimeError("conversation_inbox_index_invalid")
        return data

    def capture(
        self,
        agent_name: str,
        native_hook_event: str,
        raw_input: dict[str, Any],
        workspace: WorkspaceRecord,
        safe_refs: dict[str, Any],
        identity: Identity,
    ) -> dict[str, Any]:
        if not identity.user_id or not identity.local_device_id or not identity.team_id:
            raise ValueError("authenticated_conversation_attribution_required")
        window_id_hash = str(safe_refs.get("window_id_hash", ""))
        session_id_hash = str(safe_refs.get("session_id_hash", ""))
        window_identity_reliable = bool(
            safe_refs.get("window_identity_reliable", False)
        )
        session_identity_reliable = bool(
            safe_refs.get("session_identity_reliable", False)
        )
        inbox_ref_id = self.ref_id(workspace.workspace_id, agent_name, window_id_hash, session_id_hash)
        now_epoch = int(time.time())
        self.prune_expired(inbox_ref_id=inbox_ref_id, now_epoch=now_epoch)
        agent = canonical_agent_name(agent_name)
        role, text = hook_message(native_hook_event, raw_input, agent_name=agent)
        if not role or not text:
            return {
                "status": "no_supported_text",
                "inbox_ref_id": inbox_ref_id,
                "inbox_high_watermark": self.high_watermark(inbox_ref_id),
                "captured_count": 0,
                "raw_text_in_event": False,
            }

        input_origin = hook_input_origin(
            native_hook_event,
            raw_input,
            role,
            text,
        )
        if role == "user" and input_origin != "user_authored":
            return {
                "status": "unsupported_input_origin",
                "reason": input_origin,
                "inbox_ref_id": inbox_ref_id,
                "inbox_high_watermark": self.high_watermark(inbox_ref_id),
                "captured_count": 0,
                "raw_text_in_event": False,
            }

        cleaned = clean_inbox_text(text)
        if not cleaned:
            return {
                "status": "no_supported_text",
                "inbox_ref_id": inbox_ref_id,
                "inbox_high_watermark": self.high_watermark(inbox_ref_id),
                "captured_count": 0,
                "raw_text_in_event": False,
            }

        observed_at = str(raw_input.get("timestamp") or raw_input.get("observed_at") or now_iso())
        turn_ref = first_scalar(raw_input, ["turn_id", "turnId", "generation_id", "generationId", "message_id", "messageId"])
        content_hash = sha256_text(f"{role}:{cleaned}")
        dedupe_key = sha256_text(f"{role}:{content_hash}:{turn_ref}") if turn_ref else ""

        with self.store.lock():
            data = self._read_index()
            windows = dict(data.get("windows", {}))
            current = dict(windows.get(inbox_ref_id, {}))
            capture_epoch = max(
                now_epoch,
                int(current.get("last_capture_epoch", 0) or 0),
            )
            recent_keys = list(current.get("recent_dedupe_keys", []))
            duplicate = bool(dedupe_key and dedupe_key in recent_keys)
            if not turn_ref:
                duplicate = duplicate or (
                    str(current.get("last_role_hash", "")) == f"{role}:{content_hash}"
                    and now_epoch - int(current.get("last_capture_epoch", 0) or 0) <= 30
                )
            if duplicate:
                return {
                    "status": "duplicate",
                    "inbox_ref_id": inbox_ref_id,
                    "inbox_high_watermark": int(current.get("high_watermark", 0) or 0),
                    "captured_count": 0,
                    "raw_text_in_event": False,
                }

            cursor = int(current.get("high_watermark", 0) or 0) + 1
            record = {
                "schema_version": INBOX_SCHEMA_VERSION,
                "inbox_ref_id": inbox_ref_id,
                "workspace_id": workspace.workspace_id,
                "agent_name": canonical_agent_name(agent_name),
                "window_id_hash": window_id_hash,
                "session_id_hash": session_id_hash,
                "window_identity_reliable": window_identity_reliable,
                "session_identity_reliable": session_identity_reliable,
                "cursor": cursor,
                "role": role,
                "speaker_role": role,
                "actor_user_id": identity.user_id if role == "user" else "",
                "authenticated_user_id": identity.user_id,
                "authenticated_endpoint_id": identity.local_device_id,
                "authenticated_team_id": identity.team_id,
                "attribution_status": "authenticated_owner" if role == "user" else "authenticated_non_owner",
                "input_origin": input_origin,
                "quoted_or_forwarded": is_quoted_or_forwarded_text(cleaned),
                "text": cleaned,
                "content_hash": content_hash,
                "turn_ref_hash": stable_id("turn", turn_ref) if turn_ref else "",
                "observed_at": observed_at,
                "captured_at_epoch": capture_epoch,
                "native_hook_event": str(native_hook_event),
                "retention_days": INBOX_RETENTION_DAYS,
                "central_publish_forbidden": True,
            }
            self.store.append_jsonl(self.path_for(inbox_ref_id), record)
            if dedupe_key:
                recent_keys.append(dedupe_key)
            current.update(
                {
                    "schema_version": INBOX_SCHEMA_VERSION,
                    "inbox_ref_id": inbox_ref_id,
                    "workspace_id": workspace.workspace_id,
                    "authenticated_user_id": identity.user_id,
                    "authenticated_endpoint_id": identity.local_device_id,
                    "authenticated_team_id": identity.team_id,
                    "agent_name": canonical_agent_name(agent_name),
                    "window_id_hash": window_id_hash,
                    "session_id_hash": session_id_hash,
                    "window_identity_reliable": window_identity_reliable,
                    "session_identity_reliable": session_identity_reliable,
                    "high_watermark": cursor,
                    "first_observed_at": str(current.get("first_observed_at") or observed_at),
                    "last_observed_at": observed_at,
                    "retained_from_cursor": int(current.get("retained_from_cursor", 0) or cursor),
                    "retained_record_count": int(current.get("retained_record_count", 0) or 0) + 1,
                    "last_pruned_epoch": int(current.get("last_pruned_epoch", 0) or now_epoch),
                    "retention_cutoff_epoch": int(
                        current.get("retention_cutoff_epoch", 0)
                        or now_epoch - INBOX_RETENTION_DAYS * 24 * 60 * 60
                    ),
                    "last_role_hash": f"{role}:{content_hash}",
                    "last_capture_epoch": capture_epoch,
                    "recent_dedupe_keys": recent_keys[-128:],
                    "raw_text_stored_in_local_queue": True,
                    "retention_days": INBOX_RETENTION_DAYS,
                    "next_retention_due_epoch": minimum_positive(
                        int(current.get("next_retention_due_epoch", 0) or 0),
                        capture_epoch + INBOX_RETENTION_SECONDS,
                    ),
                    "updated_at": now_iso(),
                }
            )
            windows[inbox_ref_id] = current
            next_retention_due_epoch = earliest_retention_due(windows)
            self.store.write_json(
                self.index_path,
                {
                    **data,
                    "schema_version": INBOX_SCHEMA_VERSION,
                    "updated_at": now_iso(),
                    "windows": windows,
                    "next_retention_due_epoch": next_retention_due_epoch,
                    "raw_text_in_index": False,
                },
            )
        return {
            "status": "captured",
            "inbox_ref_id": inbox_ref_id,
            "inbox_high_watermark": cursor,
            "captured_count": 1,
            "role": role,
            "raw_text_in_event": False,
        }

    def high_watermark(self, inbox_ref_id: str) -> int:
        data = self._read_index()
        return int(data.get("windows", {}).get(inbox_ref_id, {}).get("high_watermark", 0) or 0)

    def path_for(self, inbox_ref_id: str) -> Path:
        return self.root / f"{inbox_ref_id}.jsonl"

    def prune_expired(
        self,
        workspace_id: str = "",
        inbox_ref_id: str = "",
        now_epoch: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Apply the local retention cutoff without changing monotonic inbox cursors."""

        current_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
        cutoff_epoch = current_epoch - INBOX_RETENTION_SECONDS
        checked = 0
        pruned_records = 0
        with self.store.lock():
            data = self._read_index()
            global_due = int(data.get("next_retention_due_epoch", 0) or 0)
            if not force and (global_due <= 0 or global_due > current_epoch):
                return {
                    "status": "ok",
                    "checked_windows": 0,
                    "pruned_records": 0,
                    "retention_days": INBOX_RETENTION_DAYS,
                    "next_retention_due_epoch": global_due,
                }
            windows = dict(data.get("windows", {}))
            for ref_id, item in list(windows.items()):
                if inbox_ref_id and ref_id != inbox_ref_id:
                    continue
                current = dict(item)
                if workspace_id and str(current.get("workspace_id", "")) != workspace_id:
                    continue
                next_due = int(current.get("next_retention_due_epoch", 0) or 0)
                if not force and (next_due <= 0 or next_due > current_epoch):
                    continue
                checked += 1
                try:
                    removed, current = self._prune_window_locked(ref_id, current, cutoff_epoch, current_epoch)
                except OSError as exc:
                    current["last_prune_error"] = type(exc).__name__
                    current["updated_at"] = now_iso()
                    windows[ref_id] = current
                    continue
                pruned_records += removed
                current.pop("last_prune_error", None)
                windows[ref_id] = current
            next_retention_due_epoch = earliest_retention_due(windows)
            if checked or next_retention_due_epoch != global_due:
                self.store.write_json(
                    self.index_path,
                    {
                        **data,
                        "schema_version": INBOX_SCHEMA_VERSION,
                        "updated_at": now_iso(),
                        "windows": windows,
                        "next_retention_due_epoch": next_retention_due_epoch,
                        "raw_text_in_index": False,
                        "retention_days": INBOX_RETENTION_DAYS,
                        "last_retention_run_epoch": current_epoch,
                    },
                )
        return {
            "status": "ok",
            "checked_windows": checked,
            "pruned_records": pruned_records,
            "retention_days": INBOX_RETENTION_DAYS,
            "next_retention_due_epoch": earliest_retention_due(windows),
        }

    def _prune_window_locked(
        self,
        inbox_ref_id: str,
        current: dict[str, Any],
        cutoff_epoch: int,
        now_epoch: int,
    ) -> tuple[int, dict[str, Any]]:
        path = self.path_for(inbox_ref_id)
        retained: list[dict[str, Any]] = []
        removed = 0
        pruned_through_cursor = int(current.get("pruned_through_cursor", 0) or 0)
        if path.is_file():
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        removed += 1
                        continue
                    if not isinstance(record, dict):
                        removed += 1
                        continue
                    record_epoch = record_capture_epoch(record)
                    if record_epoch is None or record_epoch <= cutoff_epoch:
                        removed += 1
                        pruned_through_cursor = max(pruned_through_cursor, int(record.get("cursor", 0) or 0))
                        continue
                    retained.append(record)
            if removed:
                body = "".join(
                    json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
                    for item in retained
                )
                self.store.write_text(path, body)

        retained_from_cursor = (
            int(retained[0].get("cursor", 0) or 0)
            if retained
            else int(current.get("high_watermark", 0) or 0) + 1
        )
        next_retention_due_epoch = (
            int(record_capture_epoch(retained[0]) or 0) + INBOX_RETENTION_SECONDS
            if retained
            else 0
        )
        current.update(
            {
                "last_pruned_epoch": now_epoch,
                "retention_cutoff_epoch": cutoff_epoch,
                "retention_days": INBOX_RETENTION_DAYS,
                "pruned_through_cursor": pruned_through_cursor,
                "retained_from_cursor": retained_from_cursor,
                "retained_record_count": len(retained),
                "retention_compaction_generation": int(
                    current.get("retention_compaction_generation", 0) or 0
                )
                + int(removed > 0),
                "next_retention_due_epoch": next_retention_due_epoch,
                "first_observed_at": str(retained[0].get("observed_at", "")) if retained else "",
                "retained_last_observed_at": str(retained[-1].get("observed_at", "")) if retained else "",
                "updated_at": now_iso(),
            }
        )
        if removed:
            current["recent_dedupe_keys"] = []
            if retained:
                last = retained[-1]
                current["last_role_hash"] = f"{last.get('role', '')}:{last.get('content_hash', '')}"
                current["last_capture_epoch"] = int(record_capture_epoch(last) or 0)
            else:
                current["last_role_hash"] = ""
                current["last_capture_epoch"] = 0
        return removed, current

    def capture_antigravity_turn(
        self,
        native_hook_event: str,
        raw_input: dict[str, Any],
        workspace: WorkspaceRecord,
        safe_refs: dict[str, Any],
        identity: Identity,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if native_hook_event.casefold() != "stop" or raw_input.get("fullyIdle") is not True:
            skipped = {"status": "not_applicable", "captured_count": 0}
            return skipped, skipped
        session_id = first_scalar(raw_input, ["session_id", "conversationId"])
        locator = first_scalar(raw_input, ["transcriptPath"])
        prompt = first_text(raw_input, ["lastUserInput"])
        turn_ref, reply = antigravity_turn(
            session_id=session_id,
            locator=locator,
            prompt=prompt,
        )
        artifact_observations = antigravity_turn_artifact_observations(
            session_id=session_id,
            locator=locator,
            prompt=prompt,
            workspace_root=Path(workspace.root_path),
        )
        turn_fields = {"turn_id": turn_ref, "timestamp": now_iso()}
        prompt_capture = self.capture(
            "antigravity", "Stop",
            {"lastUserInput": raw_input.get("lastUserInput"), **turn_fields},
            workspace, safe_refs, identity,
        )
        if not reply:
            return prompt_capture, {
                "status": "assistant_transcript_unavailable",
                "captured_count": 0,
                "artifact_observations": artifact_observations,
            }
        reply_capture = self.capture(
            "antigravity", "afterAgentResponse",
            {"last_agent_message": reply, **turn_fields},
            workspace, safe_refs, identity,
        )
        reply_capture["artifact_observations"] = artifact_observations
        return prompt_capture, reply_capture

    def capture_transcript_delta(
        self,
        agent_name: str,
        native_hook_event: str,
        raw_input: dict[str, Any],
        workspace: WorkspaceRecord,
        safe_refs: dict[str, Any],
        identity: Identity,
    ) -> dict[str, Any]:
        agent = canonical_agent_name(agent_name)
        if agent not in {"codex", "claude-code"}:
            return {"status": "not_applicable", "captured_count": 0}
        raw_locator = first_scalar(raw_input, ["transcript_path", "agent_transcript_path", "transcriptPath"])
        path = allowed_transcript_path(agent, raw_locator)
        if path is None:
            return {"status": "transcript_unavailable", "captured_count": 0}
        key = "".join(ch for ch in str(native_hook_event).lower() if ch.isalnum())
        window_id_hash = str(safe_refs.get("window_id_hash", ""))
        session_id_hash = str(safe_refs.get("session_id_hash", ""))
        window_identity_reliable = bool(
            safe_refs.get("window_identity_reliable", False)
        )
        session_identity_reliable = bool(
            safe_refs.get("session_identity_reliable", False)
        )
        inbox_ref_id = self.ref_id(workspace.workspace_id, agent, window_id_hash, session_id_hash)
        end_offset = path.stat().st_size
        if key in {"sessionstart", "userpromptsubmit", "beforesubmitprompt", "afteragentresponse", "messagedisplay"}:
            self._update_transcript_offset(
                inbox_ref_id,
                workspace,
                agent,
                window_id_hash,
                session_id_hash,
                window_identity_reliable,
                session_identity_reliable,
                path,
                end_offset,
            )
            return {
                "status": "baseline_updated",
                "inbox_ref_id": inbox_ref_id,
                "inbox_high_watermark": self.high_watermark(inbox_ref_id),
                "captured_count": 0,
            }
        if key not in {"stop", "sessionend"}:
            return {"status": "not_applicable", "captured_count": 0}

        data = self.store.read_json(self.index_path, {"windows": {}})
        current = dict(data.get("windows", {}).get(inbox_ref_id, {}))
        start_offset = current.get("native_transcript_offset")
        if start_offset is None:
            self._update_transcript_offset(
                inbox_ref_id,
                workspace,
                agent,
                window_id_hash,
                session_id_hash,
                window_identity_reliable,
                session_identity_reliable,
                path,
                end_offset,
            )
            return {
                "status": "baseline_missing",
                "inbox_ref_id": inbox_ref_id,
                "inbox_high_watermark": int(current.get("high_watermark", 0) or 0),
                "captured_count": 0,
            }
        artifact_observations = transcript_artifact_observations(
            path,
            agent,
            start_offset=int(start_offset or 0),
            workspace_root=Path(workspace.root_path),
        )
        final_text = read_transcript_final(path, int(start_offset or 0), agent)
        self._update_transcript_offset(
            inbox_ref_id,
            workspace,
            agent,
            window_id_hash,
            session_id_hash,
            window_identity_reliable,
            session_identity_reliable,
            path,
            end_offset,
        )
        if not final_text:
            return {
                "status": "no_assistant_final",
                "inbox_ref_id": inbox_ref_id,
                "inbox_high_watermark": self.high_watermark(inbox_ref_id),
                "captured_count": 0,
                "artifact_observations": artifact_observations,
            }
        captured = self.capture(
            agent_name=agent,
            native_hook_event="afterAgentResponse",
            raw_input={
                "last_agent_message": final_text,
                "turn_id": first_scalar(raw_input, ["turn_id", "turnId"]),
                "timestamp": raw_input.get("timestamp") or now_iso(),
            },
            workspace=workspace,
            safe_refs=safe_refs,
            identity=identity,
        )
        return {
            **captured,
            "status": f"transcript_{captured.get('status', 'captured')}",
            "artifact_observations": artifact_observations,
        }

    def ref_id(
        self,
        workspace_id: str,
        agent_name: str,
        window_id_hash: str,
        session_id_hash: str,
    ) -> str:
        return stable_id(
            "inbox",
            f"{workspace_id}:{canonical_agent_name(agent_name)}:{window_id_hash or session_id_hash or 'default'}",
        )

    def _update_transcript_offset(
        self,
        inbox_ref_id: str,
        workspace: WorkspaceRecord,
        agent: str,
        window_id_hash: str,
        session_id_hash: str,
        window_identity_reliable: bool,
        session_identity_reliable: bool,
        path: Path,
        offset: int,
    ) -> None:
        with self.store.lock():
            data = self._read_index()
            windows = dict(data.get("windows", {}))
            current = dict(windows.get(inbox_ref_id, {}))
            current.update(
                {
                    "schema_version": INBOX_SCHEMA_VERSION,
                    "inbox_ref_id": inbox_ref_id,
                    "workspace_id": workspace.workspace_id,
                    "agent_name": agent,
                    "window_id_hash": window_id_hash,
                    "session_id_hash": session_id_hash,
                    "window_identity_reliable": bool(window_identity_reliable),
                    "session_identity_reliable": bool(session_identity_reliable),
                    "high_watermark": int(current.get("high_watermark", 0) or 0),
                    "native_transcript_ref_id": native_transcript_ref_id(
                        agent,
                        path,
                    ),
                    "native_transcript_offset": int(offset),
                    "native_transcript_size": int(offset),
                    "retention_days": INBOX_RETENTION_DAYS,
                    "next_retention_due_epoch": int(
                        current.get("next_retention_due_epoch", 0) or 0
                    ),
                    "updated_at": now_iso(),
                }
            )
            windows[inbox_ref_id] = current
            next_retention_due_epoch = earliest_retention_due(windows)
            self.store.write_json(
                self.index_path,
                {
                    **data,
                    "schema_version": INBOX_SCHEMA_VERSION,
                    "updated_at": now_iso(),
                    "windows": windows,
                    "next_retention_due_epoch": next_retention_due_epoch,
                    "raw_text_in_index": False,
                },
            )


def hook_message(
    native_hook_event: str, payload: dict[str, Any], *, agent_name: str = "",
) -> tuple[str, str]:
    key = "".join(ch for ch in str(native_hook_event).lower() if ch.isalnum())
    if key in {"userpromptsubmit", "beforesubmitprompt"}:
        return "user", first_text(payload, ["prompt", "input", "user_message", "text"])
    if key == "stop" and agent_name == "antigravity":
        return "user", first_text(payload, ["lastUserInput"])
    if key in {"afteragentresponse", "messagedisplay", "stop"}:
        return "assistant", first_text(
            payload,
            [
                "last_agent_message",
                "last_assistant_message",
                "response",
                "agent_message",
                "message",
                "text",
                "content",
                "output",
            ],
        )
    if key == "postcompact":
        return "summary", first_text(payload, ["compact_summary", "summary"])
    return "", ""


def hook_input_origin(
    native_hook_event: str,
    payload: dict[str, Any],
    role: str,
    text: str,
) -> str:
    if role in {"assistant", "summary"}:
        return "agent_generated"
    if role != "user":
        return "system_injected"

    explicit = first_scalar(
        payload,
        ["input_origin", "prompt_origin", "message_origin"],
    ).strip().casefold().replace("-", "_")
    aliases = {
        "user": "user_authored",
        "human": "user_authored",
        "interactive": "user_authored",
        "user_authored": "user_authored",
        "product": "product_internal",
        "product_internal": "product_internal",
        "system": "system_injected",
        "system_injected": "system_injected",
        "connector": "connector_generated",
        "connector_generated": "connector_generated",
        "agent": "agent_generated",
        "agent_generated": "agent_generated",
    }
    if explicit:
        resolved = aliases.get(explicit, "system_injected")
        return (
            resolved
            if resolved in HOOK_INPUT_ORIGINS
            else "system_injected"
        )
    if is_known_product_internal_prompt(native_hook_event, text):
        return "product_internal"
    return "user_authored"


def is_known_product_internal_prompt(
    native_hook_event: str,
    text: str,
) -> bool:
    key = "".join(
        character
        for character in str(native_hook_event).casefold()
        if character.isalnum()
    )
    if key not in {"userpromptsubmit", "beforesubmitprompt"}:
        return False
    normalized = str(text or "").strip()
    if len(normalized) < 2000 or not normalized.startswith("# Overview"):
        return False
    signatures = (
        "Generate 0 to 3 hyperpersonalized suggestions for what this user can do with Codex",
        "Get an understanding of the user's intent and goals by deeply viewing their connected apps.",
        "Your job is to predict what this user specifically needs to get done.",
        "Return 0 to 3 fresh suggestions.",
    )
    return all(signature in normalized for signature in signatures)


def first_text(payload: dict[str, Any], keys: list[str]) -> str:
    for key in keys:
        text = extract_text(payload.get(key))
        if text:
            return text
    return ""


def extract_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ["text", "content", "message", "output"]:
            text = extract_text(value.get(key))
            if text:
                return text
        return ""
    if isinstance(value, list):
        return "\n".join(text for item in value if (text := extract_text(item)))
    return ""


def clean_inbox_text(value: str) -> str:
    return (
        utf8_safe_text(str(value or ""))
        .replace("\x00", "")
        .strip()[:INBOX_TEXT_LIMIT]
    )


def record_capture_epoch(record: dict[str, Any]) -> int | None:
    value = record.get("captured_at_epoch")
    if isinstance(value, (int, float)) and int(value) > 0:
        return int(value)
    observed_at = str(record.get("observed_at", "")).strip()
    if not observed_at:
        return None
    try:
        return int(datetime.fromisoformat(observed_at.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def earliest_retention_due(windows: dict[str, Any]) -> int:
    values = [
        int(item.get("next_retention_due_epoch", 0) or 0)
        for item in windows.values()
        if isinstance(item, dict)
        and int(item.get("next_retention_due_epoch", 0) or 0) > 0
    ]
    return min(values) if values else 0


def minimum_positive(*values: int) -> int:
    positive = [int(value) for value in values if int(value) > 0]
    return min(positive) if positive else 0


def first_scalar(payload: dict[str, Any], keys: list[str]) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value)
    return ""


def allowed_transcript_path(agent_name: str, locator: str) -> Path | None:
    if not locator:
        return None
    path = Path(locator).expanduser()
    try:
        resolved = path.resolve()
    except OSError:
        return None
    root_env = "SHARED_CONTEXT_CODEX_SESSIONS_ROOT" if agent_name == "codex" else "SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT"
    default_root = Path.home() / (".codex/sessions" if agent_name == "codex" else ".claude/projects")
    root = Path(os.environ.get(root_env, str(default_root))).expanduser()
    try:
        resolved.relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_file() else None


def read_transcript_final(path: Path, start_offset: int, agent_name: str) -> str:
    final_text = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(max(0, start_offset))
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                if agent_name == "codex":
                    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                    if item.get("type") == "event_msg" and payload.get("type") == "task_complete":
                        candidate = extract_text(payload.get("last_agent_message"))
                        if candidate:
                            final_text = candidate
                    elif item.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "assistant":
                        candidate = extract_text(payload.get("content"))
                        if candidate:
                            final_text = candidate
                elif str(item.get("type", "")).lower() == "assistant":
                    message = item.get("message") if isinstance(item.get("message"), dict) else item
                    candidate = extract_text(message.get("content"))
                    if candidate:
                        final_text = candidate
    except OSError:
        return ""
    return clean_inbox_text(final_text)
