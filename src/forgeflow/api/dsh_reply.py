"""Shared conversion of DSH tool events, replies and citations for both transports."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from forgeflow.knowledge.citation_metadata import source_metadata

from .case_qa import PLANNED_COST_CONTEXT

MAX_ACTIVITY = 40
MAX_LABEL = 1600
MAX_RESULT_SUMMARY = 200
MAX_RESULT_PARSE = 64_000
MAX_KNOWLEDGE_PASSAGES = 24
MAX_SOURCE_CITATIONS = 32
MCP_PREFIX = "mcp__forgeflow__"
MCP_TOOL_LABELS = {
    "workspace_summary": "workspace summary",
    "case_brief": "case",
    "get_case": "case",
    "list_cases": "case",
    "get_run": "run",
    "list_runs": "run",
    "search_evidence": "evidence search",
}
TOOL_LABELS = {"web_search": "web search", "web_fetch": "web fetch", "read_image": "read image"}
_OK_RESULT_STATUS = {"ok", "success", "completed", "done", "available", "passed"}
CITATION = re.compile(
    r"(?P<path>[A-Za-z0-9_./-]+\.(?:py|tsx|ts|md|json))(?::(?P<line>\d+))?"
)
WEB_URL = re.compile(r"https?://[^\s<>()\[\]{}]+")


def _short(value: object, limit: int = MAX_LABEL) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _tool_input(value: object) -> str:
    """Return a short, human-readable preview of a tool call's arguments.

    The original file/pattern/command/description precedence is unchanged.
    Case, run, evidence-query, path and read-offset arguments extend it so the
    read-only evidence MCP and file tools produce recognisable rows instead of
    empty ones. ``offset`` is rendered as ``path:offset`` beside a path, or as
    ``offset N`` when it is the only argument.
    """
    if not isinstance(value, dict):
        return ""
    offset = value.get("offset")
    offset = offset if isinstance(offset, int) and not isinstance(offset, bool) else None

    file_path = value.get("file_path")
    if isinstance(file_path, str) and file_path:
        return _short(f"{file_path}:{offset}" if offset is not None else file_path)

    pattern = value.get("pattern")
    if isinstance(pattern, str) and pattern:
        path = value.get("path")
        if isinstance(path, str) and path:
            return _short(f"{pattern} in {path}")
        return _short(pattern)

    for key in ("command", "description", "case_id", "run_id", "query", "path"):
        item = value.get(key)
        if isinstance(item, str) and item:
            if key == "path" and offset is not None:
                return _short(f"{item}:{offset}")
            return _short(item)

    return f"offset {offset}" if offset is not None else ""


def _mcp_label(tool: str) -> str | None:
    """Map a ForgeFlow MCP tool name onto its user-facing action label.

    The raw tool name stays on the activity step's ``kind`` for debugging; this
    label only replaces the machine name in the visible row.
    """
    if not tool.startswith(MCP_PREFIX):
        return None
    name = tool[len(MCP_PREFIX):]
    if name in MCP_TOOL_LABELS:
        return MCP_TOOL_LABELS[name]
    return name.replace("_", " ").strip() or "forgeflow"


def _tool_label(tool: str, detail: str) -> str:
    if tool == "read_image":
        return "attached image"
    if tool in TOOL_LABELS:
        return detail
    human = _mcp_label(tool)
    if human is not None:
        return f"{human} · {detail}" if detail else human
    return f"{tool} · {detail}" if detail else tool


def _first_line(value: object) -> str:
    """Return the first non-empty, whitespace-normalised line, bounded."""
    if not isinstance(value, str):
        return ""
    for line in value.splitlines():
        text = " ".join(line.split())
        if text:
            return _short(text, MAX_RESULT_SUMMARY)
    return ""


def _result_payload(value: object) -> object:
    """Parse a bounded JSON result string; leave prose and huge payloads alone."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or len(text) > MAX_RESULT_PARSE or text[0] not in "[{":
        return text
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return text


def _result_error(payload: object) -> str:
    if not isinstance(payload, dict) or "error" not in payload:
        return ""
    error = payload["error"]
    if isinstance(error, dict):
        for key in ("message", "code", "type"):
            text = _first_line(error.get(key))
            if text:
                return text
        return ""
    return _first_line(error)


def _result_status(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("status", "state"):
        value = payload.get(key)
        if isinstance(value, str):
            text = _first_line(value)
            if text and text.casefold() not in _OK_RESULT_STATUS:
                return text
    return ""


def _result_count(payload: object) -> int | None:
    if isinstance(payload, list):
        return len(payload)
    if not isinstance(payload, dict):
        return None
    for key in ("count", "returned", "matched", "total_cases"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    for key in ("items", "results", "cases", "runs", "hits", "matches", "records"):
        value = payload.get(key)
        if isinstance(value, list):
            return len(value)
    return None


def _result_summary(event: dict[str, Any]) -> str:
    """Describe one tool result without copying the payload into the activity.

    A non-success status or error text comes first, then
    count/truncated/total metadata. Plain text falls back to its first non-empty
    line, and every form is capped at ``MAX_RESULT_SUMMARY``. The final answer
    and recorded evidence are untouched.
    """
    event_status = event.get("status")
    payload = _result_payload(event.get("result"))
    parts: list[str] = []

    error = _result_error(payload)
    status = _result_status(payload)
    if error:
        parts.append(error if error.casefold().startswith("error") else f"error: {error}")
    elif status:
        parts.append(status)

    count = _result_count(payload)
    if count is not None:
        parts.append(f"{count} item" + ("" if count == 1 else "s"))

    if isinstance(payload, dict):
        if payload.get("truncated") is True:
            parts.append("truncated")
        total = payload.get("total")
        if isinstance(total, int) and not isinstance(total, bool):
            parts.append(f"total {total}")
    elif isinstance(payload, str):
        text = _first_line(payload)
        if text:
            parts.append(text)

    if event_status == "error":
        if parts and not parts[0].casefold().startswith("error"):
            parts[0] = f"error: {parts[0]}"
        elif not parts:
            parts.append("error")

    if not parts and isinstance(payload, dict):
        # Last resort: name a few fields, never their values.
        names = [str(key) for key in payload if isinstance(key, str)][:5]
        if names:
            parts.append(" · ".join(names))

    return _short(" · ".join(parts), MAX_RESULT_SUMMARY)


def _result_text(value: object) -> object:
    """Normalize SDK content blocks back to the JSON/text an MCP tool returned."""
    if isinstance(value, str):
        # DSH may coalesce the evidence and its model-only field guide into one block.
        return value.removesuffix("\n" + PLANNED_COST_CONTEXT)
    if isinstance(value, list):
        parts = [
            _result_text(item["text"]) for item in value
            if isinstance(item, dict) and isinstance(item.get("text"), str)
            and item.get("text") != PLANNED_COST_CONTEXT
        ]
        if parts:
            return "".join(parts)
    if isinstance(value, dict) and isinstance(value.get("content"), list):
        return _result_text(value["content"])
    return value


def _presentation(tool: str, payload: object) -> dict[str, Any]:
    """Attach bounded evidence structure for DSH SearchBlock/JsonTree."""
    if tool == f"{MCP_PREFIX}search_evidence" and isinstance(payload, list):
        rows = [
            {
                "kind": _short(item.get("kind"), 40) if isinstance(item, dict) else "",
                "id": _short(item.get("id"), 120) if isinstance(item, dict) else "",
                "excerpt": _short(item.get("excerpt"), 220) if isinstance(item, dict) else "",
            }
            for item in payload[:20]
            if isinstance(item, dict)
        ]
        return {"evidence": rows, "total": len(payload)}
    if tool in {
        f"{MCP_PREFIX}case_brief", f"{MCP_PREFIX}get_case",
        f"{MCP_PREFIX}list_cases", f"{MCP_PREFIX}get_run",
        f"{MCP_PREFIX}list_runs", f"{MCP_PREFIX}workspace_summary",
    } and isinstance(payload, (dict, list)):
        encoded = json.dumps(payload, ensure_ascii=False)
        if len(encoded) <= 12_000:
            return {"payload": payload}
    return {}


def _knowledge_passages(tool: str, payload: object) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect bounded reviewed-guide passages returned by project_knowledge."""
    if not isinstance(payload, dict) or not str(tool).endswith("project_knowledge"):
        return [], []
    passages: list[dict[str, Any]] = []
    rows = payload.get("passages", [])
    for item in (rows[:MAX_KNOWLEDGE_PASSAGES] if isinstance(rows, list) else []):
        if not isinstance(item, dict):
            continue
        path, start, end, text = (item.get("path"), item.get("start_line"),
                                  item.get("end_line"), item.get("text"))
        if not (isinstance(path, str) and type(start) is int and type(end) is int
                and isinstance(text, str)):
            continue
        passage = {"path": path, "start_line": start, "end_line": end, "text": text[:2000]}
        version = item.get("document_version")
        if type(version) is int and version > 0:
            passage["document_version"] = version
        for metadata_key in ("locator", "document_id"):
            value = item.get(metadata_key)
            if isinstance(value, str) and value:
                passage[metadata_key] = value[:512]
        metadata = source_metadata(item.get("source_metadata"))
        if metadata:
            passage["source_metadata"] = metadata
        passages.append(passage)
    raw_citations = payload.get("citations", [])
    citations = [item for item in raw_citations if isinstance(item, str)][:MAX_SOURCE_CITATIONS] \
        if isinstance(raw_citations, list) else []
    return passages, citations


def _answer_sources(final: str, activity: list[dict], workspace: Path,
                    passages: list[dict], tool_citations: list[str]) -> tuple[list[dict], list[str]]:
    """Retain source diversity across tool calls, without claiming sentence attribution.

    Repeated chunks from the first search must not evict a later specification
    or conflicting source. Explicitly linked sources get first priority, then
    one passage per document/version, then additional passages within the bound.
    """
    unique = []
    keys = set()
    for passage in passages:
        key = (passage["path"], passage.get("document_version"), passage.get("locator"),
               passage["start_line"], passage["end_line"])
        if key not in keys:
            keys.add(key)
            unique.append(passage)

    def explicitly_linked(passage):
        url = passage.get("source_metadata", {}).get("original_url")
        filename = passage["path"].rsplit("/", 1)[-1]
        title = passage.get("source_metadata", {}).get("title", "")
        named = bool(re.search(r"(?<![\w.-])" + re.escape(filename) + r"(?![\w-])", final))
        named = named or bool(len(title) >= 8 and title in final)
        return passage["path"] in final or bool(url and url in final) or named

    ordered = sorted(unique, key=lambda item: not explicitly_linked(item))
    selected, remainder, documents = [], [], set()
    for passage in ordered:
        document = (passage["path"], passage.get("document_version"))
        if document in documents:
            remainder.append(passage)
        else:
            selected.append(passage)
            documents.add(document)
    selected = (selected + remainder)[:MAX_KNOWLEDGE_PASSAGES]
    citations = [f"{item['path']}#{item['locator']}" if item.get("locator") else
                 f"{item['path']}:{item['start_line']}-{item['end_line']}" for item in selected]
    citations += _citations(final, workspace) + _web_citations(final)
    # Managed references must keep their captured passage/version. Other tool
    # references remain available, but are labelled as consulted material in UI.
    citations += [item for item in tool_citations if not item.startswith("document://")]
    for step in activity:
        for value in (step.get("label"), step.get("detail")):
            for found in _citations(str(value or ""), workspace):
                if found in citations or ":" not in found and any(
                        item.startswith(found + ":") for item in citations):
                    continue
                citations.append(found)
    return selected, list(dict.fromkeys(citations))[:MAX_SOURCE_CITATIONS]


def _tool_step(tool: str, raw_input: object) -> dict[str, Any]:
    detail = _tool_input(raw_input)
    return {"kind": tool, "label": _tool_label(tool, detail), "status": "active"}


def _finish_tool_step(step: dict[str, Any], event: dict[str, Any]) -> None:
    step["status"] = "done" if event.get("status") == "completed" else "failed"
    payload = _result_payload(_result_text(event.get("result")))
    summary = _result_summary({**event, "result": payload})
    if summary:
        step["detail"] = summary
    step.update(_presentation(str(step.get("kind", "")), payload))


def _citations(value: str, workspace: Path) -> list[str]:
    found: list[str] = []
    for match in CITATION.finditer(value):
        relative = match.group("path").lstrip("./")
        path = workspace / relative
        if path.is_file() and path.resolve().is_relative_to(workspace.resolve()):
            line = match.group("line")
            citation = f"{relative}:{line}" if line else relative
            if citation not in found:
                found.append(citation)
    return found


def _web_citations(value: str) -> list[str]:
    found: list[str] = []
    for match in WEB_URL.finditer(value):
        url = match.group(0).rstrip(".,;:!?)")
        if url not in found:
            found.append(url)
    return found
