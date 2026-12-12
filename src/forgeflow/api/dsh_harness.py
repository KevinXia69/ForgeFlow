"""Local-only adapter for a DeepSeek Harness headless sidecar.

The harness owns the agent loop, tool use, context compaction and session
memory. ForgeFlow owns the read-only project workspace and the business system
of record. This module only starts a headless DSH process, parses its JSON
events, and maps them onto ForgeFlow's answer/activity envelope.

No credential, raw stderr, or provider payload is returned to the client.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

from .dsh_config import DshHarnessConfig
from .dsh_reply import (
    MAX_ACTIVITY,
    _answer_sources,
    _finish_tool_step,
    _knowledge_passages,
    _result_payload,
    _result_text,
    _short,
    _tool_step,
)
from .dsh_reply import (
    MAX_KNOWLEDGE_PASSAGES as MAX_KNOWLEDGE_PASSAGES,
)
from .dsh_reply import (
    MAX_RESULT_SUMMARY as MAX_RESULT_SUMMARY,
)
from .dsh_reply import (
    _result_summary as _result_summary,
)
from .dsh_reply import (
    _tool_input as _tool_input,
)
from .dsh_reply import (
    _tool_label as _tool_label,
)
from .dsh_reply import (
    _web_citations as _web_citations,
)
from .dsh_types import DshReply, DshUnavailable
from .model_settings import assistant_model


class DshHarness(DshHarnessConfig):
    def __init__(
        self,
        *,
        cli: Path,
        patch: Path,
        home: Path,
        workspace: Path,
        node: str = "node",
        model: str = "deepseek-flash",
        timeout: float = 180.0,
        sessions_file: Path | None = None,
        knowledge_root: Path | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        self.cli = Path(cli)
        self.patch = Path(patch)
        self.home = Path(home)
        self.workspace = Path(workspace)
        self.node = node
        self.model = model
        self.reasoning_effort = (reasoning_effort or "").strip() or None
        self.provider = assistant_model()["provider"]
        self.knowledge_root = Path(knowledge_root) if knowledge_root else self.workspace
        self.timeout = timeout
        self.sessions_file = sessions_file or (workspace.parent / "dsh-sessions.json")
        self._sessions = self._load_sessions()

    @classmethod
    def from_env(cls):
        if os.environ.get("FORGEFLOW_DSH_ENABLED", "").lower() not in ("1", "true", "yes"):
            return None
        # The persistent SDK runtime is preferred when installed; the one-shot
        # CLI remains the portable fallback for review/CI images.
        try:
            from .dsh_sdk import SdkDshHarness
            sdk = SdkDshHarness.from_env()
            if sdk is not None:
                return sdk
        except ImportError:
            pass
        return cls._from_environment_paths()

    def _load_sessions(self) -> dict[str, str]:
        try:
            value = json.loads(self.sessions_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {key: item for key, item in value.items() if isinstance(item, str)} if isinstance(value, dict) else {}

    def _save_sessions(self) -> None:
        self.sessions_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.sessions_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._sessions, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(self.sessions_file)

    def _command(self, question: str, session_id: str | None) -> list[str]:
        base = [self.node, str(self.cli), "--profile", "headless", "--patch", str(self.patch), "--json"]
        if session_id:
            base += ["--session-id", session_id]
        base.extend(["--", question])
        return base

    def _env(self) -> dict[str, str]:
        from .dsh_environment import assistant_environment

        if getattr(self, "_model_closed", False):
            raise DshUnavailable("dsh_model_binding_closed")
        return assistant_environment(os.environ, home=self.home,
                                     evidence=getattr(self, "evidence_path", ""),
                                     model_api_key=getattr(self, "_model_api_key", None))

    def _parse(self, stdout: str) -> DshReply:
        final = ""
        session_id = None
        activity: list[dict[str, Any]] = []
        tools: dict[str, dict[str, Any]] = {}
        passages: list[dict[str, Any]] = []
        tool_citations: list[str] = []
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "session" and isinstance(event.get("sessionId"), str):
                session_id = event["sessionId"]
            elif kind == "tool_call":
                call_id = str(event.get("callId", ""))
                tool = _short(event.get("tool"), 40) or "tool"
                step = _tool_step(tool, event.get("input"))
                tools[call_id] = step
                activity.append(step)
            elif kind == "tool_result":
                call_id = str(event.get("callId", ""))
                step = tools.get(call_id)
                if step is not None:
                    _finish_tool_step(step, event)
                    if step["status"] == "done":
                        payload = _result_payload(_result_text(event.get("result")))
                        new_passages, new_citations = _knowledge_passages(str(step["kind"]), payload)
                        passages.extend(new_passages)
                        tool_citations.extend(new_citations)
            elif kind in ("text", "final") and isinstance(event.get("text"), str):
                final = event["text"]
        if not final:
            raise DshUnavailable("dsh_no_final")
        passages, citations = _answer_sources(final, activity, self.knowledge_root,
                                             passages, tool_citations)
        scope = "project" if citations or any(
            word in final.lower() for word in ("forgeflow", "approval", "executor", "verifier")
        ) else "general"
        return DshReply(
            answer=final,
            citations=citations,
            activity=activity[:MAX_ACTIVITY],
            session_id=session_id,
            scope=scope,
            passages=passages,
        )

    def _invoke(self, question: str, session_id: str | None):
        try:
            return subprocess.run(
                self._command(question, session_id),
                cwd=self.workspace, env=self._env(),
                capture_output=True, text=True, timeout=self.timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise DshUnavailable("dsh_unavailable") from None


    def stream(self, question: str, conversation_id: str | None = None):
        """Yield live trace snapshots and a final envelope from DSH.

        The DSH JSON events are written incrementally, so the browser sees
        thinking and tool events while the turn is still running. No raw
        stderr or provider payload crosses this boundary.
        """
        if not self.configured():
            raise DshUnavailable("dsh_not_configured")
        key = conversation_id or ""
        session_id = self._sessions.get(key) if key else None
        process = None
        activity: list[dict[str, Any]] = []
        tools: dict[str, dict[str, Any]] = {}
        passages: list[dict[str, Any]] = []
        tool_citations: list[str] = []
        final = ""
        reply_session = None
        try:
            command = self._command(question, session_id)
            try:
                process = subprocess.Popen(
                    command,
                    cwd=self.workspace,
                    env=self._env(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
            except OSError:
                raise DshUnavailable("dsh_unavailable") from None
            assert process.stdout is not None
            watchdog = threading.Timer(self.timeout, process.kill)
            watchdog.daemon = True
            watchdog.start()
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("type")
                if kind == "session" and isinstance(event.get("sessionId"), str):
                    reply_session = event["sessionId"]
                elif kind == "tool_call":
                    call_id = str(event.get("callId", ""))
                    tool = _short(event.get("tool"), 40) or "tool"
                    step = _tool_step(tool, event.get("input"))
                    tools[call_id] = step
                    activity.append(step)
                    yield {"type": "trace", "activity": activity[:MAX_ACTIVITY]}
                elif kind == "tool_result":
                    call_id = str(event.get("callId", ""))
                    step = tools.get(call_id)
                    if step is not None:
                        _finish_tool_step(step, event)
                        payload = _result_payload(_result_text(event.get("result")))
                        if step["status"] == "done":
                            new_passages, new_citations = _knowledge_passages(
                                str(step.get("kind", "")), payload)
                            passages.extend(new_passages)
                            tool_citations.extend(new_citations)
                        yield {
                            "type": "trace",
                            "activity": activity[:MAX_ACTIVITY],
                        }
                elif kind in ("text", "final") and isinstance(event.get("text"), str):
                    final = event["text"]
            watchdog.cancel()
            code = process.wait(timeout=5)
            if code != 0:
                raise DshUnavailable("dsh_failed")
            if not final:
                raise DshUnavailable("dsh_no_final")
            passages, citations = _answer_sources(final, activity, self.knowledge_root,
                                                 passages, tool_citations)
            scope = "project" if citations or any(
                word in final.lower()
                for word in ("forgeflow", "approval", "executor", "verifier")
            ) else "general"
            if key and reply_session:
                self._sessions[key] = reply_session
                self._save_sessions()
            yield {
                "type": "final",
                "model": self.model, "provider": self.provider,
                "found": True,
                "mode": "harness",
                "answer": final,
                "citations": citations,
                "passages": passages,
                "activity": activity[:MAX_ACTIVITY],
                "scope": scope,
                "session_id": reply_session,
            }
        finally:
            if "watchdog" in locals():
                watchdog.cancel()
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()

    def ask(self, question: str, conversation_id: str | None = None) -> DshReply:
        if not self.configured():
            raise DshUnavailable("dsh_not_configured")
        key = conversation_id or ""
        session_id = self._sessions.get(key) if key else None
        process = self._invoke(question, session_id)
        if process.returncode != 0 and session_id:
            # A stale mapping must not permanently break a conversation.
            process = self._invoke(question, None)
        if process.returncode != 0:
            raise DshUnavailable("dsh_failed")
        reply = self._parse(process.stdout)
        if key and reply.session_id:
            self._sessions[key] = reply.session_id
            self._save_sessions()
        return reply
