from __future__ import annotations

import json
from pathlib import Path

from .conversation_hook_transport import HOOK_TEXT_LIMIT


def codemaker_plugin_source(launch_command: list[str], shared_home: Path) -> str:
    """Generate the standalone JavaScript module for the CodeMaker CLI plugin loader."""
    return (
        f"const launchCommand = {json.dumps(launch_command)};\n"
        f"const sharedHome = {json.dumps(str(shared_home.expanduser().resolve()))};\n"
        f"const textLimit = {HOOK_TEXT_LIMIT};\n"
        + _PLUGIN_SOURCE
    )


_PLUGIN_SOURCE = r"""
import { spawn } from "node:child_process";
import { isAbsolute } from "node:path";

function validId(value) {
  return typeof value === "string" && value.length <= 256 && Boolean(value.trim());
}

function visibleText(parts) {
  let text = "";
  for (const part of parts ?? []) {
    if (part?.type !== "text" || part.synthetic || part.ignored || typeof part.text !== "string") {
      continue;
    }
    const separator = text ? "\n" : "";
    text += (separator + part.text).slice(0, textLimit - text.length);
    if (text.length >= textLimit) break;
  }
  return text.trim();
}

function deliver(eventName, payload) {
  return new Promise((resolve) => {
    try {
      const child = spawn(
        launchCommand[0],
        [...launchCommand.slice(1), "--agent", "codemaker", "--event", eventName, "--home", sharedHome],
        { shell: false, windowsHide: true, stdio: ["pipe", "pipe", "ignore"], timeout: 2000 },
      );
      let stdout = "";
      const maxStdout = 65536;
      child.stdout?.setEncoding("utf8");
      child.stdout?.on("data", (chunk) => {
        if (stdout.length < maxStdout) {
          stdout += String(chunk).slice(0, maxStdout - stdout.length);
        }
      });
      let settled = false;
      const done = (value) => {
        if (settled) return;
        settled = true;
        resolve(value);
      };
      child.once("error", () => done(null));
      child.once("close", () => {
        try {
          const parsed = stdout.trim() ? JSON.parse(stdout) : null;
          done(parsed && typeof parsed === "object" ? parsed : null);
        } catch {
          done(null);
        }
      });
      child.stdin.on("error", () => {});
      child.stdin.end(JSON.stringify(payload), "utf8");
    } catch {
      resolve(null);
    }
  });
}

export default async function sharedContextCodemaker({ client }) {
  const turns = new Map();
  const pendingSystemContext = new Map();

  return {
    "chat.message": async (input, output) => {
      try {
        if (process.env.SHARED_CONTEXT_INTERNAL_LLM_CALL === "1") return;
        const sessionId = input.sessionID;
        const message = output.message;
        const turnId = message?.id;
        if (
          !validId(sessionId) || !validId(turnId) ||
          message.role !== "user" || message.sessionID !== sessionId ||
          turns.get(sessionId)?.has(turnId)
        ) return;

        pendingSystemContext.delete(sessionId);
        const prompt = visibleText(output.parts);
        if (!prompt) return;

        const { data: session } = await client.session.get({
          path: { id: sessionId },
          signal: AbortSignal.timeout(750),
        });
        if (
          session?.id !== sessionId || session.parentID != null ||
          typeof session.directory !== "string" || !isAbsolute(session.directory)
        ) return;

        const pending = turns.get(sessionId) ?? new Map();
        if (pending.has(turnId)) return;
        const turn = { cwd: session.directory, session_id: sessionId, turn_id: turnId };
        pending.set(turnId, turn);
        turns.set(sessionId, pending);
        const result = await deliver("UserPromptSubmit", { ...turn, prompt });
        const injected = result?.hookSpecificOutput?.additionalContext;
        if (typeof injected === "string" && injected.trim()) {
          pendingSystemContext.set(sessionId, injected.trim());
        }
      } catch {}
    },

    "experimental.chat.system.transform": async (input, output) => {
      try {
        if (process.env.SHARED_CONTEXT_INTERNAL_LLM_CALL === "1") return;
        const sessionId = input?.sessionID;
        if (!validId(sessionId) || !Array.isArray(output?.system)) return;
        const injected = pendingSystemContext.get(sessionId);
        if (typeof injected === "string" && injected.trim()) {
          output.system.push(injected);
        }
      } catch {}
    },

    event: async ({ event }) => {
      try {
        if (process.env.SHARED_CONTEXT_INTERNAL_LLM_CALL === "1") return;
        const sessionId = event?.properties?.sessionID;
        if (event?.type === "session.deleted") {
          turns.delete(sessionId);
          pendingSystemContext.delete(sessionId);
          return;
        }
        if (event?.type !== "session.idle") return;
        pendingSystemContext.delete(sessionId);
        const pending = turns.get(sessionId);
        if (!pending) return;
        turns.delete(sessionId);

        const replies = new Map();
        try {
          const { data: messages } = await client.session.messages({
            path: { id: sessionId },
            query: { limit: 32 },
            signal: AbortSignal.timeout(750),
          });
          if (Array.isArray(messages)) {
            for (const { info, parts } of [...messages].reverse()) {
              if (
                info?.role !== "assistant" || info.sessionID !== sessionId ||
                !pending.has(info.parentID) || replies.has(info.parentID) ||
                info.summary || info.error
              ) continue;
              const text = visibleText(parts);
              if (text) replies.set(info.parentID, text);
              if (replies.size === pending.size) break;
            }
          }
        } finally {
          for (const [turnId, turn] of pending) {
            await deliver("Stop", { ...turn, last_assistant_message: replies.get(turnId) ?? "" });
          }
        }
      } catch {}
    },
  };
}
"""
