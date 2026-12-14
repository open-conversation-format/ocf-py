"""Codex (OpenAI Codex CLI / Desktop / IDE Extension) -> OCF exporter.

All Codex frontends share the same on-disk storage at
``~/.codex/sessions/<year>/<month>/<day>/rollout-<ts>-<uuid>.jsonl``.
The session_meta event's ``originator`` field tells us which frontend
wrote the session ("Codex Desktop", "Codex CLI", etc.).

Codex uses the **OpenAI Responses API** event shape, not Chat Completions.
This adapter maps Responses-style events into OCF's wire-strict
Chat-Completions inner message form. See module docstring for the
full mapping table.

This file exposes both a class-based adapter (:class:`CodexAdapter`)
and module-level shim functions (:func:`discover`, :func:`export_one`,
etc.) backed by a default adapter instance — older call sites keep
working while new code uses the adapter directly.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar

from ocf import __version__
from ocf.core.schema import validate_strict
from ocf.exporters._base import (
    AmbiguousMatchError,
    SessionInfo,
    SkipExport,
    SourceAdapter,
    export_all as _export_all_generic,
)
from ocf.exporters._common import ExportResult
from ocf.utils.jsonl import ZSTD_SUFFIX, iter_jsonl_tailsafe
from ocf.utils.paths import codex_archived_sessions_dir, codex_sessions_dir, home

# Top-level Codex event types
EVENT_SESSION_META = "session_meta"
EVENT_TURN_CONTEXT = "turn_context"
EVENT_RESPONSE_ITEM = "response_item"
EVENT_MSG = "event_msg"

# response_item.payload.type subtypes
RI_MESSAGE = "message"
RI_REASONING = "reasoning"
RI_FUNCTION_CALL = "function_call"
RI_FUNCTION_CALL_OUTPUT = "function_call_output"
RI_WEB_SEARCH_CALL = "web_search_call"
RI_CUSTOM_TOOL_CALL = "custom_tool_call"
RI_CUSTOM_TOOL_CALL_OUTPUT = "custom_tool_call_output"

EM_THREAD_NAME_UPDATED = "thread_name_updated"


def session_index_path(source_dir: Path | None = None) -> Path:
    """Default location of ``session_index.jsonl``.

    Convention: alongside the sessions directory's parent. For the
    default ``~/.codex/sessions/``, the index is at
    ``~/.codex/session_index.jsonl``.
    """
    if source_dir is None:
        return home() / ".codex" / "session_index.jsonl"
    return Path(source_dir).parent / "session_index.jsonl"


def load_session_index(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load ``session_index.jsonl`` as ``{session_id: row}``."""
    p = path if path is not None else session_index_path()
    if not p.exists() or not p.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = row.get("id")
            if isinstance(sid, str):
                out[sid] = row
    except OSError:
        return {}
    return out


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class CodexAdapter(SourceAdapter):
    """SourceAdapter for OpenAI Codex sessions (CLI + Desktop + IDE)."""

    name: ClassVar[str] = "codex"
    mapping_id: ClassVar[str] = "codex-responses-jsonl-v1"
    rollout_glob: ClassVar[str] = "rollout-*.jsonl"

    def __init__(
        self,
        *,
        session_index_path_override: Path | None = None,
        include_imports: bool = False,
        state_db_override: Path | None = None,
    ) -> None:
        self._index_path_override = session_index_path_override
        self._state_db_override = state_db_override
        self.include_imports = include_imports
        """Also export threads that Codex Desktop imported from another
        agent (its "external agent import": Claude Code sessions copied
        into Codex rollouts). Off by default: the copies hold only the
        dialog, stamped with the import time, while the originals are
        archived with full fidelity under their own tool. A thread that
        was continued in Codex after the import is always exported."""
        # Per-path cache to avoid re-reading the same index inside one
        # export run. Entries are NEVER reused across source_dirs.
        self._index_cache: dict[str, dict[str, dict[str, Any]]] = {}

    # ----- SourceAdapter interface ----------------------------------------

    def default_source_dirs(self) -> list[Path]:
        return [codex_sessions_dir(), codex_archived_sessions_dir()]

    def discover(
        self, source_dirs: list[Path] | Path | None = None
    ) -> list[Path]:
        """Plain ``rollout-*.jsonl`` plus zstd-compressed ``*.jsonl.zst``.

        Codex compresses finished rollouts in place. While a session is
        active (or mid-compression) both copies can exist; the plain one
        is the live file and wins.
        """
        by_name: dict[tuple[Path, str], Path] = {}
        for d in self._normalize_source_dirs(source_dirs):
            for pattern in (self.rollout_glob + ZSTD_SUFFIX, self.rollout_glob):
                try:
                    for f in d.rglob(pattern):
                        by_name[(f.parent, _rollout_name(f))] = f
                except OSError:
                    continue
        return sorted(by_name.values())

    def find_by_name(
        self,
        query: str,
        *,
        source_dirs: list[Path] | Path | None = None,
        case_sensitive: bool = False,
    ) -> list[Path]:
        if not query.strip():
            return []
        index = self._resolve_index_for_dirs(source_dirs)
        matches: list[Path] = []
        for path in self.discover(source_dirs):
            corpus = self._codex_search_corpus(path, index)
            if self._match(corpus, query, case_sensitive=case_sensitive):
                matches.append(path)
        return matches

    def export_one(
        self, source: Path, *, validate: bool = True
    ) -> dict[str, Any]:
        return _convert_codex_session(
            source,
            session_index=self._resolve_index_for_source(Path(source)),
            validate=validate,
            include_imports=self.include_imports,
            import_registry=self._import_registry(),
            thread_names=self._thread_names(),
        )

    def _thread_names(self) -> dict[str, str]:
        """Thread id -> name from Codex's ``state_<n>.sqlite`` (cached until
        refresh()). Paginated rollouts no longer carry
        ``thread_name_updated`` and many threads are missing from
        ``session_index.jsonl``; the threads table has them all."""
        key = "__state_thread_names__"
        if key not in self._index_cache:
            db = self._state_db_override or find_state_db(codex_sessions_dir().parent)
            self._index_cache[key] = load_thread_names(db) if db else {}
        return self._index_cache[key]

    def _import_registry(self) -> dict[str, dict[str, Any]]:
        """``imported_thread_id`` -> record from Codex Desktop's
        ``external_agent_session_imports.json`` (cached until refresh())."""
        key = "__external_imports__"
        if key not in self._index_cache:
            self._index_cache[key] = load_import_registry()
        return self._index_cache[key]

    # ----- Session info (for ``ocf list``) ----------------------------------

    def session_info(self, source: Path) -> SessionInfo:
        """Peek session_meta + session_index for title, cwd, model."""
        session_id, cwd, originator = _peek_session_meta(source)
        title: str | None = None
        model: str | None = None
        created_at: datetime | None = None

        if session_id:
            index = self._resolve_index_for_source(source)
            row = index.get(session_id)
            if row:
                tn = row.get("thread_name")
                if isinstance(tn, str) and tn:
                    title = tn
                md = row.get("model")
                if isinstance(md, str) and md:
                    model = md
            if title is None:
                title = self._thread_names().get(session_id)

        # Parse created_at from filename: rollout-<ISO>-<UUID>.jsonl
        name = Path(_rollout_name(source)).stem  # e.g. rollout-2026-04-26T10-00-00-<uuid>
        if name.startswith("rollout-") and len(name) > 30:
            ts_part = name[len("rollout-"):].rsplit("-", 5)[0]
            # Approximate: replace the T-separator hyphens back
            try:
                created_at = datetime.fromisoformat(
                    ts_part.replace("Z", "+00:00")
                )
            except ValueError:
                pass

        project: str | None = None
        if cwd:
            parts = _split_cwd(cwd)
            project = parts[-1] if parts else cwd

        return SessionInfo(
            source=source,
            session_id=session_id or name,
            title=title,
            project=project,
            created_at=created_at,
            model=model,
        )

    # ----- Internal helpers -----------------------------------------------

    def _resolve_index_for_dirs(
        self, source_dirs: list[Path] | Path | None
    ) -> dict[str, dict[str, Any]]:
        """Pick the right session_index for a discover/find run."""
        if self._index_path_override is not None:
            return self._load_index_cached(self._index_path_override)
        if source_dirs is not None:
            for d in self._normalize_source_dirs(source_dirs):
                idx = self._load_index_cached(session_index_path(d))
                if idx:
                    return idx
        return self._load_index_cached(session_index_path())

    def _resolve_index_for_source(
        self, source: Path
    ) -> dict[str, dict[str, Any]]:
        """Pick the right session_index by walking up from a source file.

        Codex puts sessions at ``<root>/sessions/<y>/<m>/<d>/rollout-*``
        and the index at ``<root>/session_index.jsonl``. Walking parents
        until ``session_index.jsonl`` is found handles arbitrary roots
        (default home, custom dirs, test fixtures).
        """
        if self._index_path_override is not None:
            return self._load_index_cached(self._index_path_override)
        for parent in source.resolve().parents:
            candidate = parent / "session_index.jsonl"
            if candidate.exists():
                return self._load_index_cached(candidate)
            if parent == Path.home():
                break
        return self._load_index_cached(session_index_path())

    def _load_index_cached(
        self, path: Path
    ) -> dict[str, dict[str, Any]]:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in self._index_cache:
            self._index_cache[key] = load_session_index(path)
        return self._index_cache[key]

    def _codex_search_corpus(
        self, path: Path, index: dict[str, dict[str, Any]]
    ) -> str:
        parts: list[str] = [path.name]
        # Folder names from any of our default source dirs
        for d in self.default_source_dirs():
            try:
                rel = path.resolve().relative_to(d.resolve())
                parts.extend(rel.parent.parts)
                break
            except ValueError:
                continue
        session_id, cwd, originator = _peek_session_meta(path)
        if session_id:
            parts.append(session_id)
            row = index.get(session_id)
            if row:
                tn = row.get("thread_name")
                if isinstance(tn, str) and tn:
                    parts.append(tn)
        if cwd:
            parts.append(cwd)
            parts.extend(_split_cwd(cwd))
        if originator:
            parts.append(originator)
        return " ".join(parts)


# ---------------------------------------------------------------------------
# Module-level shims (backward-compat with v0 API)
# ---------------------------------------------------------------------------

DEFAULT_SOURCE_DIR_FN = codex_sessions_dir
MAPPING_ID = CodexAdapter.mapping_id
ROLLOUT_GLOB = CodexAdapter.rollout_glob

_default_adapter: CodexAdapter | None = None


def _adapter() -> CodexAdapter:
    global _default_adapter
    if _default_adapter is None:
        _default_adapter = CodexAdapter()
    return _default_adapter


def discover(source_dir: Path | None = None) -> list[Path]:
    return _adapter().discover(source_dir)


def find_by_name(
    query: str,
    *,
    source_dir: Path | None = None,
    case_sensitive: bool = False,
    session_index: dict[str, dict[str, Any]] | None = None,
) -> list[Path]:
    # Fresh adapter per call so the per-test source_dir wins over any
    # cached real-machine index from a prior call.
    adapter = CodexAdapter()
    if session_index is not None:
        # Pre-seed cache so the explicit index is used regardless of
        # source_dirs path.
        adapter._index_cache["__explicit__"] = session_index  # noqa: SLF001

        def _force(_dirs=None):  # noqa: ANN001
            return session_index
        adapter._resolve_index_for_dirs = _force  # type: ignore[assignment]
    return adapter.find_by_name(
        query, source_dirs=source_dir, case_sensitive=case_sensitive
    )


def find_by_id(
    session_id: str, *, source_dir: Path | None = None
) -> list[Path]:
    return _adapter().find_by_id(session_id, source_dirs=source_dir)


def export_one(
    source: Path,
    *,
    validate: bool = True,
    session_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if session_index is not None:
        return _convert_codex_session(
            source, session_index=session_index, validate=validate
        )
    return _adapter().export_one(source, validate=validate)


def export_all(
    out_dir: Path,
    *,
    sources: Iterable[Path] | None = None,
    source_dir: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> ExportResult:
    """Bulk runner. Validates source_dir exists when no explicit sources given,
    matching the v0 API contract."""
    if sources is None and source_dir is None:
        src = codex_sessions_dir()
        if not src.exists():
            raise FileNotFoundError(
                f"Codex sessions directory not found: {src}. "
                "Pass source_dir=... explicitly if Codex is installed elsewhere."
            )
    if sources is None and source_dir is not None:
        if not Path(source_dir).exists():
            raise FileNotFoundError(
                f"Codex sessions directory not found: {source_dir}. "
                "Pass source_dir=... explicitly if Codex is installed elsewhere."
            )
    return _export_all_generic(
        _adapter(),
        out_dir,
        sources=sources,
        source_dirs=source_dir,
        force=force,
        dry_run=dry_run,
    )


def resolve_sources(
    source: Path | str | None,
    *,
    source_dir: Path | None = None,
    case_sensitive: bool = False,
) -> list[Path]:
    return _adapter().resolve_sources(
        source, source_dirs=source_dir, case_sensitive=case_sensitive
    )


# ---------------------------------------------------------------------------
# Conversion logic (format-specific, called from CodexAdapter.export_one)
# ---------------------------------------------------------------------------

IMPORT_TURN_PREFIX = "external-import-turn"
"""Turn ids Codex Desktop gives the turns it copied from another agent."""

IMPORT_REGISTRY_NAME = "external_agent_session_imports.json"


STATE_DB_PATTERN = re.compile(r"^state_(\d+)\.sqlite$")
TITLE_MAX = 100


def find_state_db(codex_home: Path) -> Path | None:
    """The newest ``state_<n>.sqlite`` in the Codex home (state_5 in 2026-12)."""
    best: tuple[int, Path] | None = None
    try:
        entries = list(Path(codex_home).iterdir())
    except OSError:
        return None
    for path in entries:
        m = STATE_DB_PATTERN.match(path.name)
        if m and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), path)
    return best[1] if best else None


def load_thread_names(db: Path) -> dict[str, str]:
    """Thread id -> display name from the ``threads`` table.

    ``name`` is the thread's name (set by Codex or renamed by the user).
    Without one, Codex's ``title`` is just the first user message, often
    paragraphs long; its first line, clipped, serves as the title then.
    """
    try:
        con = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
        if "id" not in cols:
            return {}
        name_col = "name" if "name" in cols else "NULL"
        title_col = "title" if "title" in cols else "NULL"
        rows = con.execute(f"SELECT id, {name_col}, {title_col} FROM threads").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    out: dict[str, str] = {}
    for tid, name, title in rows:
        if isinstance(name, str) and name.strip():
            out[tid] = name.strip()
        elif isinstance(title, str) and title.strip():
            line = title.strip().splitlines()[0].strip()
            out[tid] = line if len(line) <= TITLE_MAX else line[: TITLE_MAX - 3].rstrip() + "..."
    return out


def load_import_registry(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Codex Desktop's record of imported threads, keyed by thread id."""
    path = path or codex_sessions_dir().parent / IMPORT_REGISTRY_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    records = data.get("records") if isinstance(data, dict) else None
    out: dict[str, dict[str, Any]] = {}
    for rec in records or []:
        if isinstance(rec, dict) and isinstance(rec.get("imported_thread_id"), str):
            out[rec["imported_thread_id"]] = rec
    return out


def import_turns(events: list[dict[str, Any]]) -> tuple[int, int]:
    """(imported turns, native turns) by the events' ``turn_id``."""
    imported: set[str] = set()
    native: set[str] = set()
    for ev in events:
        p = ev.get("payload")
        tid = p.get("turn_id") if isinstance(p, dict) else None
        if isinstance(tid, str) and tid:
            (imported if tid.startswith(IMPORT_TURN_PREFIX) else native).add(tid)
    return len(imported), len(native)


def _convert_codex_session(
    source: Path,
    *,
    session_index: dict[str, dict[str, Any]],
    validate: bool,
    include_imports: bool = True,
    import_registry: dict[str, dict[str, Any]] | None = None,
    thread_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Pure function: Codex rollout file -> OCF document dict."""
    events = list(iter_jsonl_tailsafe(source))
    n_imported, n_native = import_turns(events)
    if n_imported and not n_native and not include_imports:
        raise SkipExport(
            "Codex import of a session from another agent (only the dialog, "
            "with import timestamps); the original is archived under its own tool"
        )

    sm = next((e for e in events if e.get("type") == EVENT_SESSION_META), None)
    if sm is None:
        raise ValueError(
            f"No session_meta event found in {source.name}; "
            "not a recognizable Codex rollout file."
        )
    sm_payload = sm.get("payload", {}) or {}
    session_id = sm_payload.get("id") or _hash_short(_rollout_name(source))
    cwd = sm_payload.get("cwd") or None
    originator = sm_payload.get("originator")
    cli_version = sm_payload.get("cli_version")
    codex_source = sm_payload.get("source")
    model_provider = sm_payload.get("model_provider")
    base_instr = sm_payload.get("base_instructions") or {}
    base_instr_text = base_instr.get("text") if isinstance(base_instr, dict) else None

    started_at = _parse_iso(sm.get("timestamp")) or _parse_iso(
        sm_payload.get("timestamp")
    )
    ended_at: datetime | None = started_at

    title: str | None = None
    row = session_index.get(session_id)
    if row and isinstance(row.get("thread_name"), str):
        title = row["thread_name"]
    for ev in events:
        if ev.get("type") == EVENT_MSG:
            p = ev.get("payload", {}) or {}
            if p.get("type") == EM_THREAD_NAME_UPDATED:
                tn = p.get("thread_name")
                if isinstance(tn, str) and tn:
                    title = tn
    if not title:
        title = (thread_names or {}).get(session_id)

    messages: list[dict[str, Any]] = []
    current_model: str | None = None
    default_model: str | None = None
    counter = 0

    def next_msg_id() -> str:
        nonlocal counter
        counter += 1
        return f"msg_{counter:04d}"

    for ev in events:
        ts = _parse_iso(ev.get("timestamp"))
        if ts is not None:
            ended_at = ts
        t = ev.get("type")
        p = ev.get("payload", {}) or {}

        if t == EVENT_TURN_CONTEXT:
            m = p.get("model")
            if isinstance(m, str) and m:
                current_model = m
                if default_model is None:
                    default_model = m
            continue

        if t == EVENT_RESPONSE_ITEM:
            sub = p.get("type")
            if sub == RI_MESSAGE:
                env = _envelope_from_message(
                    p, ts, next_msg_id, model=current_model
                )
                if env is not None:
                    messages.append(env)
                continue
            if sub == RI_REASONING:
                messages.append(
                    _envelope_from_reasoning(
                        p, ts, next_msg_id, model=current_model
                    )
                )
                continue
            if sub in (RI_FUNCTION_CALL, RI_WEB_SEARCH_CALL, RI_CUSTOM_TOOL_CALL):
                messages.append(
                    _envelope_from_function_call(
                        p, ts, next_msg_id, model=current_model, kind=sub
                    )
                )
                continue
            if sub in (RI_FUNCTION_CALL_OUTPUT, RI_CUSTOM_TOOL_CALL_OUTPUT):
                messages.append(
                    _envelope_from_function_call_output(
                        p, ts, next_msg_id, kind=sub
                    )
                )
                continue
            continue
        continue

    if not messages:
        raise SkipExport("no messages")

    conversation: dict[str, Any] = {
        "id": f"conv_codex_{session_id}",
        "title": title,
        "created_at": _format_iso(started_at) or _now_iso(),
        "default_model": default_model,
        "source": {
            "platform": "codex",
            "export_tool": "ocf-py",
            "original_id": _rollout_name(source),
        },
        "produced_by": {
            "tool": "ocf-py",
            "version": __version__,
            "mapping_id": CodexAdapter.mapping_id,
        },
        "meta": {
            "codex": {
                "session_id": session_id,
                "originator": originator,
                "cli_version": cli_version,
                "source": codex_source,
                "model_provider": model_provider,
                "absolute_path_at_capture": cwd,
                "base_instructions_present": bool(base_instr_text),
                "raw_format": "responses-api-jsonl",
            }
        },
    }
    if n_imported:
        record = (import_registry or {}).get(session_id) or {}
        origin = record.get("source_path")
        if isinstance(origin, str):
            origin = origin.removeprefix("\\\\?\\")  # Windows long-path prefix
        conversation["meta"]["codex"]["imported"] = {
            "imported_turns": n_imported,
            "native_turns": n_native,
            "from": origin,
        }
    if ended_at is not None:
        conversation["updated_at"] = _format_iso(ended_at)
    if cwd:
        conversation["project"] = {
            "id": _project_id(cwd),
            "name": _project_name(cwd),
            "platform_id": None,
            "description": cwd,
        }
    if base_instr_text:
        conversation["meta"]["codex"]["base_instructions_text"] = base_instr_text
    # Paginated history (Codex >= 0.16x): a long thread continues in a new
    # rollout file whose session_meta points back at the previous page.
    history_base = sm_payload.get("history_base")
    if isinstance(history_base, dict):
        conversation["meta"]["codex"]["history_base"] = history_base

    doc: dict[str, Any] = {
        "ocf_version": "0.1.0",
        "conversation": conversation,
        "messages": messages,
    }

    if validate:
        validate_strict(doc)

    return doc


# ---------------------------------------------------------------------------
# Envelope builders + small helpers
# ---------------------------------------------------------------------------

def _envelope_from_message(
    payload: dict[str, Any],
    ts: datetime | None,
    next_id,
    *,
    model: str | None,
) -> dict[str, Any] | None:
    role = payload.get("role")
    if role not in ("user", "assistant", "developer", "system"):
        return None
    content_blocks: list[dict[str, Any]] = []
    for block in payload.get("content", []) or []:
        if not isinstance(block, dict):
            continue
        bt = block.get("type")
        if bt in ("input_text", "output_text", "text"):
            text = block.get("text", "")
            if isinstance(text, str):
                content_blocks.append({"type": "text", "text": text})

    inner: dict[str, Any] = {"role": role}
    if content_blocks:
        if len(content_blocks) == 1:
            inner["content"] = content_blocks[0]["text"]
        else:
            inner["content"] = content_blocks
    else:
        inner["content"] = None if role == "assistant" else ""

    envelope: dict[str, Any] = {
        "id": next_id(),
        "id_origin": "synthesized",
        "message": inner,
        "meta": {
            "codex_render": {
                "raw_event_type": "response_item.message",
                "original_role": role,
            }
        },
    }
    if ts is not None:
        envelope["created_at"] = _format_iso(ts)
    if role == "assistant" and model:
        envelope["model"] = model
    return envelope


def _envelope_from_reasoning(
    payload: dict[str, Any],
    ts: datetime | None,
    next_id,
    *,
    model: str | None,
) -> dict[str, Any]:
    summary = payload.get("summary") or []
    text_parts: list[str] = []
    for s in summary:
        if isinstance(s, dict):
            txt = s.get("text")
            if isinstance(txt, str):
                text_parts.append(txt)
        elif isinstance(s, str):
            text_parts.append(s)
    plain = payload.get("content")
    if isinstance(plain, str):
        text_parts.append(plain)
    thinking_text = "\n".join(p for p in text_parts if p) or "[encrypted reasoning]"

    envelope: dict[str, Any] = {
        "id": next_id(),
        "id_origin": "synthesized",
        "message": {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": thinking_text}],
        },
        "meta": {
            "codex_render": {
                "raw_event_type": "response_item.reasoning",
                "summary_present": bool(summary),
                "encrypted_content_present": bool(payload.get("encrypted_content")),
            }
        },
    }
    enc = payload.get("encrypted_content")
    if isinstance(enc, str):
        envelope["meta"]["codex_render"]["encrypted_content"] = enc
    if ts is not None:
        envelope["created_at"] = _format_iso(ts)
    if model:
        envelope["model"] = model
    return envelope


def _envelope_from_function_call(
    payload: dict[str, Any],
    ts: datetime | None,
    next_id,
    *,
    model: str | None,
    kind: str,
) -> dict[str, Any]:
    name = payload.get("name") or kind
    args = payload.get("arguments")
    if isinstance(args, str):
        args_str = args
    elif args is None:
        args_str = "{}"
    else:
        args_str = json.dumps(args, separators=(",", ":"))
    call_id = payload.get("call_id") or payload.get("id") or f"call_{next_id()}"

    envelope: dict[str, Any] = {
        "id": next_id(),
        "id_origin": "synthesized",
        "message": {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "id_origin": "source"
                    if (payload.get("call_id") or payload.get("id"))
                    else "synthesized",
                    "type": "function",
                    "function": {"name": name, "arguments": args_str},
                }
            ],
        },
        "meta": {
            "codex_render": {"raw_event_type": f"response_item.{kind}"}
        },
    }
    if ts is not None:
        envelope["created_at"] = _format_iso(ts)
    if model:
        envelope["model"] = model
    return envelope


def _envelope_from_function_call_output(
    payload: dict[str, Any],
    ts: datetime | None,
    next_id,
    *,
    kind: str,
) -> dict[str, Any]:
    call_id = payload.get("call_id") or payload.get("id") or "call_unknown"
    output = payload.get("output")
    if isinstance(output, str):
        content_value: Any = output
    elif output is None:
        content_value = ""
    else:
        content_value = json.dumps(output, separators=(",", ":"))
    envelope: dict[str, Any] = {
        "id": next_id(),
        "id_origin": "synthesized",
        "message": {
            "role": "tool",
            "tool_call_id": call_id,
            "content": content_value,
        },
        "meta": {
            "codex_render": {"raw_event_type": f"response_item.{kind}"}
        },
    }
    if ts is not None:
        envelope["created_at"] = _format_iso(ts)
    return envelope


def _peek_session_meta(
    path: Path,
) -> tuple[str | None, str | None, str | None]:
    try:
        for ev in iter_jsonl_tailsafe(path):
            if ev.get("type") == EVENT_SESSION_META:
                p = ev.get("payload", {})
                return (
                    p.get("id") if isinstance(p.get("id"), str) else None,
                    p.get("cwd") if isinstance(p.get("cwd"), str) else None,
                    p.get("originator") if isinstance(p.get("originator"), str) else None,
                )
            return None, None, None
    except OSError:
        pass
    return None, None, None


def _split_cwd(cwd: str) -> list[str]:
    cwd_norm = cwd.replace("\\", "/")
    return [part for part in cwd_norm.split("/") if part]


def _parse_iso(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        n = float(value)
        if n > 4_000_000_000:
            n /= 1000.0
        return datetime.fromtimestamp(n, tz=timezone.utc)
    if isinstance(value, str):
        s = value.replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(s).astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _format_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash_short(value: str, length: int = 16) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _rollout_name(source: Path) -> str:
    """Filename without a ``.zst`` suffix - stable across compression."""
    return Path(source).name.removesuffix(ZSTD_SUFFIX)


def _project_id(cwd: str) -> str:
    return f"proj_{_hash_short(cwd, 12)}"


def _project_name(cwd: str) -> str:
    parts = _split_cwd(cwd)
    return parts[-1] if parts else cwd


__all__ = [
    "DEFAULT_SOURCE_DIR_FN",
    "MAPPING_ID",
    "ROLLOUT_GLOB",
    "AmbiguousMatchError",
    "CodexAdapter",
    "session_index_path",
    "load_session_index",
    "discover",
    "find_by_name",
    "find_by_id",
    "resolve_sources",
    "export_one",
    "export_all",
]
