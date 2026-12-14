"""Google Antigravity conversations (IDE, CLI ``agy``, ACP harness).

Antigravity keeps one data directory per harness: ``~/.gemini/antigravity``
(IDE / SDK), ``~/.gemini/antigravity-cli``, ``~/.gemini/antigravity-ide``,
``<GEMINI_HOME>/antigravity-acp``. T3 Code runs agy with a home of its own
per provider instance: ``~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp``.

Inside a data directory each conversation has

- ``brain/<uuid>/.system_generated/logs/transcript_full.jsonl``: one JSON
  object per step (the source this adapter reads; ``transcript.jsonl`` is
  a clipped variant with doubly JSON-encoded tool arguments, used only as
  a fallback),
- ``conversations/<uuid>.db``: the store of record, SQLite with protobuf
  blobs (not read: no public schema, see the exporters README),
- titles and workspace in ``conversation_summaries.db`` and
  ``annotations/<uuid>.pbtxt``.

Step mapping:

- ``USER_INPUT`` -> user message, verbatim. Harnesses wrap the typed
  text (``<USER_REQUEST>`` with ``<user_request>`` inside; T3 Code adds
  about 6 KB of ``<t3_code_instructions>`` to every turn). The wrapper is
  what the model received, so it stays, like Codex's preamble.
- ``PLANNER_RESPONSE`` -> assistant message: ``content`` text,
  ``thinking`` block, ``tool_calls`` (``[{name, args}]``), model, tokens.
- other model steps after a planner response with tool calls -> tool
  results, paired with the calls in order (the mirror has no call ids).
- ``SYSTEM_MESSAGE`` and other system steps -> system messages.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import unquote, urlparse

from ocf import __version__
from ocf.core.schema import validate_strict
from ocf.exporters._base import SessionInfo, SkipExport, SourceAdapter
from ocf.utils.jsonl import iter_jsonl_tailsafe
from ocf.utils.paths import home

MAPPING_ID = "antigravity-brain-transcript-v1"
APP_DIR_NAMES = ("antigravity", "antigravity-cli", "antigravity-ide", "antigravity-acp")
TRANSCRIPT_NAMES = ("transcript_full.jsonl", "transcript.jsonl")
LOGS_DIR = Path(".system_generated") / "logs"

_TOOL_HEADER = re.compile(r"\A(?:(Created|Completed) At: (\S+)\n)+")
_TITLE_PBTXT = re.compile(r'^\s*title:\s*"((?:[^"\\]|\\.)*)"', re.M)


def antigravity_app_dirs() -> list[Path]:
    """All known Antigravity data directories on this machine."""
    gemini = Path(os.environ.get("GEMINI_HOME") or home() / ".gemini")
    dirs = [gemini / name for name in APP_DIR_NAMES]
    t3 = Path(os.environ.get("T3CODE_HOME") or home() / ".t3")
    providers = t3 / "userdata" / "providers" / "antigravity"
    try:
        dirs += sorted(p / "antigravity-acp" for p in providers.iterdir() if p.is_dir())
    except OSError:
        pass
    return dirs


def conversation_id(source: Path) -> str:
    """``<app>/brain/<uuid>/.system_generated/logs/<transcript>`` -> uuid."""
    return Path(source).parents[2].name


def app_dir_of(source: Path) -> Path:
    return Path(source).parents[4]


class AntigravityAdapter(SourceAdapter):
    """SourceAdapter for Google Antigravity's brain transcripts."""

    name: ClassVar[str] = "antigravity"
    mapping_id: ClassVar[str] = MAPPING_ID
    rollout_glob: ClassVar[str] = TRANSCRIPT_NAMES[0]

    def default_source_dirs(self) -> list[Path]:
        return antigravity_app_dirs()

    def discover(self, source_dirs: list[Path] | Path | None = None) -> list[Path]:
        """One transcript per conversation; ``transcript_full`` preferred.

        A source dir may be a data directory (with ``brain/``) or the
        ``brain`` directory itself.
        """
        found: list[Path] = []
        for d in self._normalize_source_dirs(source_dirs):
            brain = d / "brain" if (d / "brain").is_dir() else d
            try:
                conversations = sorted(p for p in brain.iterdir() if p.is_dir())
            except OSError:
                continue
            for conv in conversations:
                logs = conv / LOGS_DIR
                for name in TRANSCRIPT_NAMES:
                    if (logs / name).is_file():
                        found.append(logs / name)
                        break
        return found

    def ocf_filename_for(self, source: Path) -> str:
        return f"antigravity-{conversation_id(source)}.ocf.json"

    def session_info(self, source: Path) -> SessionInfo:
        meta = conversation_metadata(app_dir_of(source), conversation_id(source))
        return SessionInfo(
            source=source,
            session_id=conversation_id(source),
            title=meta.get("title") or None,
            project=_project_name(meta["workspace"]) if meta.get("workspace") else None,
        )

    def export_one(self, source: Path, *, validate: bool = True) -> dict[str, Any]:
        return convert_transcript(source, validate=validate)


# ---------------------------------------------------------------------------
# Titles and workspace
# ---------------------------------------------------------------------------

def conversation_metadata(app_dir: Path, conv_id: str) -> dict[str, Any]:
    """Title, workspace path and summary fields for one conversation."""
    meta: dict[str, Any] = {}
    db = app_dir / "conversation_summaries.db"
    if db.is_file():
        try:
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            try:
                con.row_factory = sqlite3.Row
                row = con.execute(
                    "SELECT * FROM conversation_summaries WHERE conversation_id = ?", (conv_id,)
                ).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            row = None
        if row is not None:
            keys = row.keys()
            if "title" in keys and row["title"]:
                meta["title"] = row["title"]
            if "workspace_uris" in keys and row["workspace_uris"]:
                meta["workspace"] = _first_workspace(row["workspace_uris"])
            for key in ("parent_conversation_id", "agent_name", "project_id"):
                if key in keys and row[key]:
                    meta[key] = row[key]
    if not meta.get("title"):
        title = _annotation_title(app_dir / "annotations" / f"{conv_id}.pbtxt")
        if title:
            meta["title"] = title
    return meta


def _first_workspace(raw: str) -> str | None:
    try:
        uris = json.loads(raw)
    except (ValueError, TypeError):
        return None
    for uri in uris if isinstance(uris, list) else []:
        if isinstance(uri, str) and uri.startswith("file://"):
            path = unquote(urlparse(uri).path)
            if re.match(r"^/[A-Za-z]:/", path):  # file:///C:/... on Windows
                path = path[1:]
            return path
    return None


def _annotation_title(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    m = _TITLE_PBTXT.search(text)
    if not m:
        return None
    # Text-format protobuf escapes non-ASCII as octal byte sequences.
    raw = codecs.escape_decode(m.group(1).encode("utf-8"))[0]
    return raw.decode("utf-8", "replace") or None


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------

def convert_transcript(source: Path, *, validate: bool = True) -> dict[str, Any]:
    """Pure function: brain transcript -> OCF document dict."""
    source = Path(source)
    conv_id = conversation_id(source)
    steps = sorted(
        (s for s in iter_jsonl_tailsafe(source) if isinstance(s, dict)),
        key=lambda s: s.get("step_index") if isinstance(s.get("step_index"), int) else 0,
    )

    messages: list[dict[str, Any]] = []
    pending: list[str] = []  # tool call ids of the last planner response
    models: list[str] = []
    first_request: str | None = None

    for step in steps:
        idx = step.get("step_index")
        stype = step.get("type") or ""
        ssource = step.get("source") or ""
        env = _envelope(step, idx)
        content = _text(step.get("content"))

        if stype == "USER_INPUT":
            env["message"] = {"role": "user", "content": content}
            first_request = first_request or _typed_text(content)
            pending = []
        elif stype == "PLANNER_RESPONSE":
            blocks: list[dict[str, Any]] = []
            thinking = _text(step.get("thinking"))
            if thinking:
                blocks.append({"type": "thinking", "thinking": thinking})
            if content:
                blocks.append({"type": "text", "text": content})
            calls = _tool_calls(step.get("tool_calls"), idx)
            pending = [c["id"] for c in calls]
            if not blocks and not calls:
                continue
            inner: dict[str, Any] = {"role": "assistant"}
            if blocks:
                inner["content"] = content if len(blocks) == 1 and content else blocks
            else:
                inner["content"] = None
            if calls:
                inner["tool_calls"] = calls
            env["message"] = inner
            model = step.get("model")
            if isinstance(model, str) and model:
                env["model"] = model
                models.append(model)
            usage = _usage(step)
            if usage:
                env["usage"] = usage
        elif ssource == "MODEL" and pending:
            body, started, finished = _strip_tool_header(content)
            env["message"] = {"role": "tool", "tool_call_id": pending.pop(0), "content": body}
            env["status"] = _tool_status(step)
            if started and finished:
                env["duration_ms"] = max(0, int((finished - started).total_seconds() * 1000))
        else:
            if not content:
                continue
            role = "assistant" if ssource == "MODEL" else "system"
            text = content if role == "system" else f"[{stype or 'step'}]\n{content}"
            env["message"] = {"role": role, "content": text}
        messages.append(env)

    if not any(m["message"]["role"] in ("user", "assistant") for m in messages):
        raise SkipExport("no user or assistant steps")

    app_dir = app_dir_of(source)
    meta = conversation_metadata(app_dir, conv_id)
    created = _first_ts(messages) or datetime.now(tz=timezone.utc)
    updated = max((m.get("created_at") for m in messages if m.get("created_at")), default=None)
    title = meta.get("title") or _fallback_title(first_request)

    ag_meta: dict[str, Any] = {
        "conversation_id": conv_id,
        "app_dir": app_dir.name,
        "transcript": source.name,
        "raw_format": "antigravity-brain-transcript-jsonl",
    }
    for key in ("parent_conversation_id", "agent_name", "project_id"):
        if meta.get(key):
            ag_meta[key] = meta[key]

    conversation: dict[str, Any] = {
        "id": f"conv_antigravity_{conv_id}",
        "title": title,
        "created_at": _format_ts(created),
        "default_model": models[0] if models else None,
        "source": {"platform": "antigravity", "export_tool": "ocf-py", "original_id": conv_id},
        "produced_by": {"tool": "ocf-py", "version": __version__, "mapping_id": MAPPING_ID},
        "meta": {"antigravity": ag_meta},
    }
    if updated:
        conversation["updated_at"] = updated
    workspace = meta.get("workspace")
    if workspace:
        conversation["project"] = {
            "id": f"proj_{hashlib.sha256(workspace.encode('utf-8')).hexdigest()[:12]}",
            "name": _project_name(workspace),
            "platform_id": None,
            "description": workspace,
        }

    doc = {"ocf_version": "0.1.0", "conversation": conversation, "messages": messages}
    if validate:
        validate_strict(doc)
    return doc


def _typed_text(content: str) -> str:
    """The typed request inside a harness wrapper, for the fallback title
    only (the message itself keeps the full content)."""
    m = re.search(r"<user_request>(.*?)</user_request>", content, re.S)
    return m.group(1).strip() if m else content


def _envelope(step: dict[str, Any], idx: Any) -> dict[str, Any]:
    ag: dict[str, Any] = {"step_index": idx, "type": step.get("type"), "source": step.get("source")}
    if step.get("status") not in (None, "DONE"):
        ag["status"] = step.get("status")
    env: dict[str, Any] = {
        "id": f"step-{idx}",
        "id_origin": "synthesized",
        "message": {},
        "meta": {"antigravity": ag},
    }
    ts = _parse_ts(step.get("created_at"))
    if ts is not None:
        env["created_at"] = _format_ts(ts)
    return env


def _tool_calls(raw: Any, idx: Any) -> list[dict[str, Any]]:
    calls = []
    for n, call in enumerate(raw if isinstance(raw, list) else [], 1):
        if not isinstance(call, dict):
            continue
        args = call.get("args")
        arguments = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
        calls.append({
            "id": f"step-{idx}-call-{n}",
            "id_origin": "synthesized",
            "type": "function",
            "function": {"name": str(call.get("name") or "tool"), "arguments": arguments},
        })
    return calls


def _usage(step: dict[str, Any]) -> dict[str, int]:
    usage = {}
    for src, dst in (("input_tokens", "input"), ("output_tokens", "output"),
                     ("cache_read_tokens", "cache_read")):
        value = step.get(src)
        if isinstance(value, int) and value >= 0:
            usage[dst] = value
    return usage


def _tool_status(step: dict[str, Any]) -> str:
    status = step.get("status")
    if status in ("CANCELED", "INTERRUPTED"):
        return "cancelled"
    exit_code = step.get("exit_code")
    if status == "ERROR" or (isinstance(exit_code, int) and exit_code != 0):
        return "error"
    return "ok"


def _strip_tool_header(content: str) -> tuple[str, datetime | None, datetime | None]:
    """Tool results start with ``Created At: ...`` / ``Completed At: ...``."""
    m = _TOOL_HEADER.match(content)
    if not m:
        return content, None, None
    stamps = dict(re.findall(r"(Created|Completed) At: (\S+)", m.group(0)))
    return (content[m.end():].lstrip("\n"), _parse_ts(stamps.get("Created")),
            _parse_ts(stamps.get("Completed")))


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _fallback_title(text: str | None) -> str | None:
    if not text:
        return None
    line = text.strip().splitlines()[0] if text.strip() else ""
    return (line[:77] + "...") if len(line) > 80 else (line or None)


def _project_name(path: str) -> str:
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    return parts[-1] if parts else path


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _format_ts(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_ts(messages: list[dict[str, Any]]) -> datetime | None:
    for m in messages:
        ts = _parse_ts(m.get("created_at"))
        if ts is not None:
            return ts
    return None


__all__ = [
    "AntigravityAdapter",
    "MAPPING_ID",
    "antigravity_app_dirs",
    "conversation_metadata",
    "convert_transcript",
]
