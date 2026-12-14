"""``ocf`` — command-line interface.

The ``ocf`` console script (declared in ``pyproject.toml``) is a thin
wrapper over the source adapters in :mod:`ocf.exporters`. It exists
so you can drop a one-line cron job somewhere and stop thinking about
incremental archival of your AI sessions::

    ocf export codex           --out ~/ocf-archive
    ocf export claude-code-cli --out ~/ocf-archive
    ocf export claude-code-app --out ~/ocf-archive
    ocf export claude-cowork-app --out ~/ocf-archive
    ocf export cursor          --out ~/ocf-archive

All exporters share the manifest, so re-running is fast — only new or
modified sessions get re-converted. Pair it with the ``--source``
locator to grab a single session by UUID, by file/directory path, or by
fuzzy title query::

    ocf export claude-code-app --out ./out --source "HGF Migration"
    ocf export cursor          --out ./out --source 06984dd8-3c87-44b8-92e5-90237e74eb94

The ``list`` subcommand mirrors discovery without touching the output
side, useful for sanity-checking what a tool can see on this machine
before you commit to a sweep.

Design notes
------------

- **Argparse, no third-party dep.** Adding ``click``/``typer`` for two
  subcommands isn't worth the dependency-tree weight.
- **Exit codes:** 0 on full success, 1 if any source failed conversion
  or no source matched ``--source``, 2 on user/environment errors
  (missing source dir), 130 on Ctrl-C.
- **Tool registry** maps CLI tool names to either exporter *modules*
  (codex, cursor) or :class:`_AdapterShim` wrappers around
  :class:`SourceAdapter` subclasses (the Claude variants).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ocf import __version__
from ocf.exporters import codex as _codex
from ocf.exporters import cursor as _cursor
from ocf.exporters._base import (
    AmbiguousMatchError,
    SessionInfo,
    SkipExport,
    SourceAdapter,
    export_all as _export_all_generic,
)
from ocf.exporters._common import ExportResult
from ocf.exporters.antigravity import AntigravityAdapter
from ocf.exporters.chatgpt import ChatGPTAdapter
from ocf.exporters.claude_ai import ClaudeAiAdapter
from ocf.exporters.claude_code import (
    ClaudeCodeCliAdapter,
    ClaudeCodeAppAdapter,
    ClaudeCoworkAppAdapter,
)
from ocf.exporters.codex import CodexAdapter
from ocf.exporters.cursor import CursorAdapter
from ocf.renderers import RENDERERS, render_all, select_ocf_files
from ocf.watchers import WATCHERS, WatchState


# ---------------------------------------------------------------------------
# Adapter shim: adapts a SourceAdapter to the module-level API shape
# ---------------------------------------------------------------------------

class _AdapterShim:
    """Wrap a :class:`SourceAdapter` into the duck-typed module API.

    The CLI dispatches to tool backends via ``tool.export_all()``,
    ``tool.discover()``, ``tool.resolve_sources()``. Exporter modules
    (codex, cursor) expose these as module-level functions; the Claude
    variant adapters use this shim. All tool entries also expose
    ``.adapter`` for features that need the adapter directly (``list``
    with session_info, ``render --tool`` pipeline).
    """

    def __init__(self, adapter: SourceAdapter) -> None:
        self.adapter = adapter

    def discover(
        self, source_dir: list[Path] | Path | None = None
    ) -> list[Path]:
        return self.adapter.discover(source_dir)

    def resolve_sources(
        self,
        source: Path | str | None,
        *,
        source_dir: list[Path] | Path | None = None,
        case_sensitive: bool = False,
    ) -> list[Path]:
        return self.adapter.resolve_sources(
            source, source_dirs=source_dir, case_sensitive=case_sensitive
        )

    def export_all(
        self,
        out_dir: Path,
        *,
        sources: Iterable[Path] | None = None,
        source_dir: list[Path] | Path | None = None,
        force: bool = False,
        dry_run: bool = False,
        keep_newer: bool = False,
    ) -> ExportResult:
        if sources is None and source_dir is not None:
            dirs = source_dir if isinstance(source_dir, list) else [source_dir]
            for d in dirs:
                if not Path(d).exists():
                    raise FileNotFoundError(
                        f"Source directory not found: {d}"
                    )
        return _export_all_generic(
            self.adapter,
            out_dir,
            sources=sources,
            source_dirs=source_dir,
            force=force,
            dry_run=dry_run,
            keep_newer=keep_newer,
        )


# Tool dispatch table. Every entry is an _AdapterShim wrapping the
# tool's SourceAdapter. This gives uniform access to both the
# module-level API (discover, export_all, resolve_sources) and the
# adapter itself (session_info, export_one).
_TOOLS: dict[str, _AdapterShim] = {
    "chatgpt": _AdapterShim(ChatGPTAdapter()),
    "claude-ai": _AdapterShim(ClaudeAiAdapter()),
    "codex": _AdapterShim(CodexAdapter()),
    "claude-code-cli": _AdapterShim(ClaudeCodeCliAdapter()),
    "claude-code-app": _AdapterShim(ClaudeCodeAppAdapter()),
    "claude-cowork-app": _AdapterShim(ClaudeCoworkAppAdapter()),
    "cursor": _AdapterShim(CursorAdapter()),
    "antigravity": _AdapterShim(AntigravityAdapter()),
}


def main(argv: list[str] | None = None) -> int:
    """Console-script entry point. Returns a process exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    try:
        if args.command == "export":
            return _cmd_export(args)
        if args.command == "list":
            return _cmd_list(args)
        if args.command == "render":
            return _cmd_render(args)
        if args.command == "index":
            return _cmd_index(args)
        if args.command == "watch":
            return _cmd_watch(args)
        if args.command == "sync":
            from ocf.sync.cli import cmd_sync

            return cmd_sync(args)
        if args.command == "app":
            from ocf.sync.cli import cmd_app

            return cmd_app(args)
    except FileNotFoundError as exc:
        # Missing source directory is a user/environment problem, not a bug.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except AmbiguousMatchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        for cand in exc.candidates:
            print(f"  {cand}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130

    parser.print_help()
    return 0


# ---------------------------------------------------------------------------
# Argparse
# ---------------------------------------------------------------------------

_TOOL_CHOICES = sorted(_TOOLS)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ocf",
        description=(
            "Open Conversation Format toolkit. Convert AI session storage "
            "(ChatGPT, Claude.ai, Codex, Claude Code, Cursor) into portable OCF documents."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"ocf-py {__version__}",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # ---- export -------------------------------------------------------
    p_export = sub.add_parser(
        "export",
        help="Convert sessions to OCF documents.",
        description=(
            "Sweep a tool's session storage and write OCF documents to "
            "OUT. Re-runs are incremental: unchanged sessions are skipped "
            "via the manifest. Pass --source to scope to one session by "
            "UUID, path, or fuzzy title."
        ),
    )
    p_export.add_argument(
        "tool",
        choices=_TOOL_CHOICES,
        help=f"One of: {', '.join(_TOOL_CHOICES)}",
    )
    p_export.add_argument(
        "--out",
        type=Path,
        default=Path("./ocf-archive"),
        help="Output directory for OCF files (default: ./ocf-archive).",
    )
    p_export.add_argument(
        "--source",
        default=None,
        help=(
            "Optional source locator: file path, directory, UUID, or "
            "fuzzy title query. Without this flag, all sessions are "
            "swept."
        ),
    )
    p_export.add_argument(
        "--source-dir",
        dest="source_dir",
        default=None,
        type=Path,
        help=(
            "Override the tool's default source directory "
            "(advanced; usually unnecessary)."
        ),
    )
    p_export.add_argument(
        "--force",
        action="store_true",
        help="Re-export every session even if the manifest says skip.",
    )
    p_export.add_argument(
        "--include-imports",
        dest="include_imports",
        action="store_true",
        help=(
            "codex only: also export threads Codex Desktop imported from other "
            "agents (copies of Claude Code sessions, skipped by default)."
        ),
    )
    p_export.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Report what would happen; do not write any files.",
    )
    p_export.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress per-file lines; print only the summary.",
    )

    # ---- list ---------------------------------------------------------
    p_list = sub.add_parser(
        "list",
        help="List discovered sessions with metadata (title, project, date).",
        description=(
            "Show the sessions a tool can see in its default source "
            "directory (or the path passed to --source-dir). Default "
            "output is a formatted table with title, project, date, and "
            "model. Use --paths for raw file paths (pipe-friendly)."
        ),
    )
    p_list.add_argument(
        "tool",
        choices=_TOOL_CHOICES,
        help=f"One of: {', '.join(_TOOL_CHOICES)}",
    )
    p_list.add_argument(
        "--source-dir",
        dest="source_dir",
        default=None,
        type=Path,
        help="Override the tool's default source directory.",
    )
    p_list.add_argument(
        "--paths",
        action="store_true",
        help="Output raw file paths instead of a formatted table.",
    )
    p_list.add_argument(
        "--query",
        default=None,
        help="Filter to sessions matching this UUID or fuzzy title.",
    )
    p_list.add_argument(
        "--all",
        dest="show_all",
        action="store_true",
        help=(
            "Include empty (ghost) sessions in the output. By default "
            "they are hidden — they exist as composer rows but have no "
            "messages and would be skipped on export."
        ),
    )

    # ---- render -------------------------------------------------------
    render_format_choices = sorted(set(RENDERERS))
    p_render = sub.add_parser(
        "render",
        help="Render sessions or OCF documents to Markdown.",
        description=(
            "Two modes:\n\n"
            "  Direct:  ocf render --tool claude-code-cli --source 'HGF' --out ./md --simple\n"
            "  From OCF: ocf render ./ocf-archive/ --out ./md\n\n"
            "Direct mode (--tool) exports source sessions to OCF in-memory, "
            "then renders to Markdown in one step. From-OCF mode reads "
            "existing *.ocf.json files. Both support all filter and "
            "formatting flags."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_render.add_argument(
        "input",
        nargs="*",
        type=Path,
        default=None,
        help=(
            "OCF files or directories containing *.ocf.json. "
            "Not needed when --tool is used."
        ),
    )
    p_render.add_argument(
        "--tool",
        dest="tool",
        choices=_TOOL_CHOICES,
        default=None,
        help=(
            "Source tool for direct rendering (skips the OCF export step). "
            "Discovers sessions from the tool's storage and renders them "
            "to Markdown in one pipeline."
        ),
    )
    p_render.add_argument(
        "--source",
        default=None,
        help=(
            "Session locator for --tool mode: UUID, file path, or "
            "fuzzy title query. Without this, all sessions are rendered."
        ),
    )
    p_render.add_argument(
        "--source-dir",
        dest="render_source_dir",
        default=None,
        type=Path,
        help="Override the tool's default source directory (--tool mode only).",
    )
    p_render.add_argument(
        "--out",
        type=Path,
        default=Path("./ocf-rendered"),
        help="Output directory (default: ./ocf-rendered).",
    )
    p_render.add_argument(
        "--format",
        dest="format",
        choices=render_format_choices,
        default="md",
        help=f"Output format. One of: {', '.join(render_format_choices)}.",
    )
    p_render.add_argument(
        "--query",
        default=None,
        help=(
            "Filter to OCF docs matching this fuzzy title query, UUID, "
            "or source.original_id."
        ),
    )
    p_render.add_argument(
        "--platform",
        default=None,
        help="Filter to docs whose conversation.source.platform == VALUE.",
    )
    p_render.add_argument(
        "--project",
        default=None,
        help="Filter to docs whose conversation.project matches VALUE.",
    )
    p_render.add_argument(
        "--since",
        default=None,
        help=(
            "Filter to docs created on/after this ISO date "
            "(e.g. 2026-01-01 or 2026-04-26T00:00:00Z)."
        ),
    )
    p_render.add_argument(
        "--force",
        action="store_true",
        help="Re-render every input even if the manifest says skip.",
    )
    p_render.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Report what would happen; do not write any files.",
    )
    p_render.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress per-file lines; print only the summary.",
    )
    p_render.add_argument(
        "--simple",
        action="store_true",
        help=(
            "Cursor-native-export-style output: H1 title, '---' "
            "separators, no front matter / no tool calls / no "
            "thinking blocks. Optimized for human reading rather "
            "than indexing."
        ),
    )

    # ---- index --------------------------------------------------------
    p_index = sub.add_parser(
        "index",
        help="Index sessions into Meilisearch for full-text search.",
        description=(
            "Push sessions into a Meilisearch index.\n\n"
            "  From the archive (recommended - the archive is the source of truth):\n"
            "             ocf index --url URL --from-archive ./ocf-archive\n"
            "  From this machine's live sessions:\n"
            "             ocf index --url URL [--tool claude-code-app] [--watch]\n\n"
            "Sessions are rendered to Markdown and pushed as searchable\n"
            "documents with filterable facets (tool, project, model, date).\n"
            "Re-indexing is idempotent (upsert by document ID; both modes\n"
            "derive the ID from the OCF archive filename)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_index.add_argument(
        "--url",
        default="http://localhost:7700",
        help="Meilisearch URL (default: http://localhost:7700).",
    )
    p_index.add_argument(
        "--key",
        default=None,
        help="Meilisearch API key (or set MEILI_MASTER_KEY env var).",
    )
    p_index.add_argument(
        "--index-name",
        dest="index_name",
        default="ocf-sessions",
        help="Meilisearch index name (default: ocf-sessions).",
    )
    p_index.add_argument(
        "--tool",
        choices=_TOOL_CHOICES,
        default=None,
        help=(
            "Index only this tool. Without this flag, all tools are indexed."
        ),
    )
    p_index.add_argument(
        "--from-archive",
        dest="from_archive",
        type=Path,
        default=None,
        help=(
            "Index the OCF documents of this archive directory instead of "
            "the live session storage. Empty documents are skipped."
        ),
    )
    p_index.add_argument(
        "--recovered",
        type=Path,
        default=None,
        help=(
            "With --from-archive: also push the *.meili.json documents in this "
            "directory verbatim (sessions recovered from an earlier index)."
        ),
    )
    p_index.add_argument(
        "--remove",
        nargs="+",
        metavar="DOC",
        default=None,
        help=(
            "Delete every chunk of these documents (archive file stems, the "
            "index field 'doc') from the index and exit."
        ),
    )
    p_index.add_argument(
        "--watch",
        action="store_true",
        help="Keep running and re-index changed sessions every --interval seconds.",
    )
    p_index.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="Poll interval in seconds for --watch mode (default: 30).",
    )
    p_index.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress per-session lines; print only summaries.",
    )

    # ---- watch --------------------------------------------------------
    watch_choices = sorted(WATCHERS)
    p_watch = sub.add_parser(
        "watch",
        help="Live-monitor a tool's sessions for new / empty / ghost behavior.",
        description=(
            "Poll the tool's session storage on a fixed interval and "
            "emit events as new sessions appear, messages get appended, "
            "tool calls happen, or composers stay empty past a threshold "
            "(Cursor-specific ghost-session detection). Press Ctrl+C to "
            "exit."
        ),
    )
    p_watch.add_argument(
        "tool",
        choices=watch_choices,
        help=f"Currently supported: {', '.join(watch_choices)}.",
    )
    p_watch.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="Poll interval in seconds (default: 5).",
    )
    p_watch.add_argument(
        "--no-ui",
        dest="no_ui",
        action="store_true",
        help="Plain stdout instead of the Rich live UI (cron-friendly).",
    )

    # ---- sync / app ---------------------------------------------------
    from ocf.sync.cli import add_parsers as _add_sync_parsers

    _add_sync_parsers(sub, _TOOL_CHOICES)

    return parser


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def _cmd_export(args: argparse.Namespace) -> int:
    module = _TOOLS[args.tool]
    source_dir = args.source_dir
    if hasattr(module.adapter, "include_imports"):
        module.adapter.include_imports = bool(getattr(args, "include_imports", False))

    if args.source is None:
        result = module.export_all(
            args.out,
            source_dir=source_dir,
            force=args.force,
            dry_run=args.dry_run,
            keep_newer=not args.force,
        )
    else:
        sources = module.resolve_sources(args.source, source_dir=source_dir)
        if not sources:
            print(
                f"no sessions matched: {args.source!r}",
                file=sys.stderr,
            )
            return 1
        if not args.quiet:
            print(f"resolved {len(sources)} source(s) for {args.source!r}")
        result = module.export_all(
            args.out,
            sources=sources,
            force=args.force,
            dry_run=args.dry_run,
            keep_newer=not args.force,
        )

    if not args.quiet:
        for src in result.new:
            print(f"new      {src}")
        for src in result.updated:
            print(f"updated  {src}")
        for src in result.skipped:
            print(f"skipped  {src}")

    if not args.quiet:
        for src in result.vanished:
            print(f"vanished {src} (moved or compressed by the tool during the run)")
    for src, reason in result.kept_newer:
        print(f"kept     {src}: not overwritten, {reason} (--force overwrites)")

    if args.dry_run:
        print(f"[dry-run] {result.summary()}")
    else:
        print(result.summary())

    if result.failed:
        for src, msg in result.failed:
            print(f"FAILED   {src}: {msg}", file=sys.stderr)
        return 1
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    tool = _TOOLS[args.tool]
    source_dir = args.source_dir

    if args.query is not None:
        sources = tool.resolve_sources(args.query, source_dir=source_dir)
    else:
        sources = tool.discover(source_dir=source_dir)

    # Resolve session_info once — needed for both --paths (ghost filter)
    # and the table view. Adapters that don't fill is_empty just leave
    # it False, so the default-hide behavior is a no-op there.
    adapter = tool.adapter
    infos: list[SessionInfo] = []
    for s in sources:
        try:
            infos.append(adapter.session_info(s))
        except Exception:
            infos.append(SessionInfo(source=s, session_id=s.stem))

    total = len(infos)
    ghost = sum(1 for i in infos if i.is_empty)
    lost = sum(1 for i in infos if i.is_lost)
    real = total - ghost - lost

    # Default keeps lost sessions visible — they're useful to *see*
    # (you know what content the tool destroyed) even though they
    # can't be exported. Ghost sessions are hidden because they
    # carry no information at all.
    visible = (
        infos if args.show_all
        else [i for i in infos if not i.is_empty]
    )
    # Oldest first → newest at the bottom, so the most recent session
    # is what you see right above the summary footer. Sessions without
    # a created_at fall to the top (datetime.min sort key).
    from datetime import datetime, timezone
    _epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    visible.sort(key=lambda i: i.created_at or _epoch_min)

    if args.paths:
        for info in visible:
            print(info.source)
    else:
        _print_session_table(visible)

    print(f"total: {total}", file=sys.stderr)
    print(f"ghost: {ghost}", file=sys.stderr)
    if lost:
        print(f"lost:  {lost}", file=sys.stderr)
    print(f"real:  {real}", file=sys.stderr)
    return 0


def _print_session_table(infos: list[SessionInfo]) -> None:
    """Print a formatted session table to stdout."""
    if not infos:
        return

    # Column widths: ID 8, Title 40, Project 20, Date 10, Model 20
    hdr = (
        f"{'ID':<8}  {'Title':<40}  {'Project':<20}  "
        f"{'Created':<10}  {'Model':<20}"
    )
    sep = (
        f"{'-'*8}  {'-'*40}  {'-'*20}  {'-'*10}  {'-'*20}"
    )
    print(hdr)
    print(sep)

    for info in infos:
        sid = info.session_id[:8]
        raw_title = info.title or "-"
        if info.is_lost:
            raw_title = f"[lost] {raw_title}"
        title = raw_title[:40]
        project = (info.project or "-")[:20]
        date = (
            info.created_at.strftime("%Y-%m-%d")
            if info.created_at
            else "-"
        )
        model = (info.model or "-")[:20]
        print(f"{sid:<8}  {title:<40}  {project:<20}  {date:<10}  {model:<20}")


def _cmd_render(args: argparse.Namespace) -> int:
    from datetime import datetime

    # ---- validation of mutually exclusive modes --------------------------
    has_tool = args.tool is not None
    has_input = bool(args.input)

    if not has_tool and not has_input:
        print(
            "error: specify either --tool <TOOL> (direct pipeline) or "
            "positional input paths (OCF files)",
            file=sys.stderr,
        )
        return 2
    if has_tool and has_input:
        # Common UX: ``ocf render --tool X --source Y output.md``
        # Treat a single positional as the output path, not as input.
        if len(args.input) == 1:
            args.out = args.input[0]
            args.input = []
            has_input = False
        else:
            print(
                "error: --tool and positional input paths are mutually exclusive",
                file=sys.stderr,
            )
            return 2

    renderer_cls = RENDERERS[args.format]
    # Only the Markdown renderer takes a simple flag today; pass it
    # selectively so other renderer classes don't get unexpected kwargs.
    if renderer_cls.__name__ == "MarkdownRenderer":
        renderer = renderer_cls(simple=args.simple)
    else:
        renderer = renderer_cls()

    # ---- Direct pipeline: --tool mode ------------------------------------
    if has_tool:
        return _render_from_tool(args, renderer)

    # ---- From-OCF mode: positional input paths ---------------------------
    since: datetime | None = None
    if args.since is not None:
        try:
            since = datetime.fromisoformat(args.since.replace("Z", "+00:00"))
        except ValueError:
            print(
                f"error: --since value {args.since!r} is not a valid ISO date",
                file=sys.stderr,
            )
            return 2

    selected = select_ocf_files(
        args.input,
        query=args.query,
        platform=args.platform,
        project=args.project,
        since=since,
    )
    if not selected:
        print("no OCF documents matched the selection", file=sys.stderr)
        return 1
    if not args.quiet:
        print(f"selected {len(selected)} OCF document(s) for rendering")

    result = render_all(
        renderer,
        args.out,
        sources=selected,
        force=args.force,
        dry_run=args.dry_run,
    )

    if not args.quiet:
        for src in result.new:
            print(f"new      {src}")
        for src in result.updated:
            print(f"updated  {src}")
        for src in result.skipped:
            print(f"skipped  {src}")

    if args.dry_run:
        print(f"[dry-run] {result.summary()}")
    else:
        print(result.summary())

    if result.failed:
        for src, msg in result.failed:
            print(f"FAILED   {src}: {msg}", file=sys.stderr)
        return 1
    return 0


def _render_from_tool(args: argparse.Namespace, renderer: Any) -> int:
    """Direct pipeline: source → OCF (in memory) → rendered output.

    No intermediate OCF files on disk. Each session is exported,
    rendered, and written in one pass.
    """
    import os

    tool = _TOOLS[args.tool]
    adapter = tool.adapter
    source_dir = getattr(args, "render_source_dir", None)

    # Discover or resolve sessions
    if args.source is not None:
        sources = tool.resolve_sources(args.source, source_dir=source_dir)
        if not sources:
            print(
                f"no sessions matched: {args.source!r}",
                file=sys.stderr,
            )
            return 1
    else:
        sources = tool.discover(source_dir=source_dir)

    if not sources:
        print("no sessions found", file=sys.stderr)
        return 1

    out_path_arg = Path(args.out)

    # Single-file output: ``ocf render --tool X --source Y output.md``
    # When the output path looks like a file (has an extension) and
    # exactly one session is being rendered, write directly to that file
    # instead of treating it as a directory.
    single_file = out_path_arg.suffix and len(sources) == 1

    if not single_file:
        out_path_arg.mkdir(parents=True, exist_ok=True)

    if not args.quiet:
        print(f"rendering {len(sources)} session(s) from {args.tool}")

    new_count = 0
    skip_count = 0
    fail_count = 0

    for src in sources:
        try:
            doc = adapter.export_one(src, validate=False)
        except SkipExport:
            skip_count += 1
            continue
        except Exception as exc:
            if not args.quiet:
                print(f"FAILED   {src}: {exc}", file=sys.stderr)
            fail_count += 1
            continue

        # Render to output
        try:
            rendered = renderer.render(doc)
        except Exception as exc:
            if not args.quiet:
                print(f"FAILED   {src} (render): {exc}", file=sys.stderr)
            fail_count += 1
            continue

        if single_file:
            out_path = out_path_arg
        else:
            ocf_name = adapter.ocf_filename_for(src)
            out_name = renderer.output_filename_for(Path(ocf_name))
            out_path = out_path_arg / out_name

        if not args.dry_run:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_path.with_suffix(out_path.suffix + ".tmp")
            tmp.write_text(rendered, encoding="utf-8")
            os.replace(tmp, out_path)

        if not args.quiet and not args.dry_run:
            print(f"new      {out_path}")
        new_count += 1

    label = "[dry-run] " if args.dry_run else ""
    print(
        f"{label}{new_count} rendered, {skip_count} skipped, "
        f"{fail_count} failed"
    )
    return 1 if fail_count else 0


def _cmd_index(args: argparse.Namespace) -> int:
    """Index sessions into Meilisearch."""
    import os
    import time

    try:
        import meilisearch
    except ImportError:
        print(
            "error: meilisearch package not installed.\n"
            "  pip install meilisearch",
            file=sys.stderr,
        )
        return 2

    from ocf.indexers.meilisearch import DEFAULT_INDEX, ensure_index

    if args.from_archive is not None:
        if args.watch or args.tool:
            print("error: --from-archive cannot be combined with --watch or --tool",
                  file=sys.stderr)
            return 2
        if not args.from_archive.is_dir():
            print(f"error: archive directory not found: {args.from_archive}",
                  file=sys.stderr)
            return 2
    elif args.recovered is not None:
        print("error: --recovered requires --from-archive", file=sys.stderr)
        return 2

    # Connect. Key: --key, MEILI_MASTER_KEY, else the key OCF Sync keeps
    # in the system credential store for this URL.
    api_key = args.key or os.environ.get("MEILI_MASTER_KEY") or ""
    if not api_key:
        from ocf.sync import secrets

        api_key = secrets.get_key(args.url) or ""
    try:
        client = meilisearch.Client(args.url, api_key)
        client.health()
    except Exception as exc:
        print(f"error: cannot connect to Meilisearch at {args.url}: {exc}", file=sys.stderr)
        return 2

    index_name = args.index_name or DEFAULT_INDEX
    index = ensure_index(client, index_name)

    if args.remove:
        import json
        from ocf.indexers.meilisearch import wait_for_tasks

        docs = ", ".join(json.dumps(d) for d in args.remove)
        # get_documents counts exactly; search hit estimates stop at 1000.
        before = index.get_documents(
            {"filter": f"doc IN [{docs}]", "limit": 1, "fields": ["id"]}).total
        task = index.delete_documents(filter=f"doc IN [{docs}]")
        failed = wait_for_tasks(client, [task.task_uid])
        if failed:
            print(f"error: delete failed: {failed[task.task_uid]}", file=sys.stderr)
            return 1
        print(f"removed {before} chunks of {len(args.remove)} document(s) from {index_name}")
        return 0

    if args.from_archive is not None:
        print(f"indexing archive {args.from_archive} into {args.url}/indexes/{index_name}")
        result = _index_archive(args, index, client)
        print(
            f"{result.indexed} sessions indexed as {result.chunks} chunks, "
            f"{result.skipped} skipped (empty), "
            f"{result.failed} failed"
        )
        return 1 if result.failed else 0

    # Which tools to index
    if args.tool:
        tools = {args.tool: _TOOLS[args.tool]}
    else:
        tools = _TOOLS

    if args.watch:
        print(f"watching for changes every {args.interval}s (Ctrl+C to stop)")
        print(f"index: {args.url}/indexes/{index_name}")
        # Track mtime+size per source for delta detection
        known: dict[str, tuple[float, int]] = {}
        while True:
            result = _index_all_tools(
                tools, index, client, args, known_state=known
            )
            if result.indexed > 0 and not args.quiet:
                print(
                    f"[{time.strftime('%H:%M:%S')}] "
                    f"+{result.indexed} sessions ({result.chunks} chunks) indexed, "
                    f"{result.skipped} unchanged, "
                    f"{result.failed} failed"
                )
            time.sleep(args.interval)
    else:
        print(f"indexing into {args.url}/indexes/{index_name}")
        result = _index_all_tools(tools, index, client, args)
        print(
            f"{result.indexed} sessions indexed as {result.chunks} chunks, "
            f"{result.skipped} skipped, "
            f"{result.failed} failed"
        )
        return 1 if result.failed else 0


_ARCHIVE_BATCH = 200


def _index_archive(args: Any, index: Any, client: Any) -> Any:
    """One pass over an OCF archive directory (+ optional recovered docs)."""
    from ocf.indexers.meilisearch import (
        IndexResult,
        enqueue_documents,
        iter_archive_documents,
        iter_recovered_documents,
        wait_for_tasks,
    )

    result = IndexResult()
    batch: list[dict[str, Any]] = []
    pending_sessions = 0
    archived_sessions: set[str] = set()
    # task uid -> (sessions, chunks) it carries; resolved once at the end
    enqueued: dict[int, tuple[int, int]] = {}

    def flush() -> None:
        nonlocal pending_sessions
        if not batch:
            return
        try:
            enqueued[enqueue_documents(index, list(batch))] = (pending_sessions, len(batch))
        except Exception as exc:  # noqa: BLE001
            print(f"error: push failed for {pending_sessions} sessions: {exc}", file=sys.stderr)
            result.failed += pending_sessions
        batch.clear()
        pending_sessions = 0

    def add(chunks: list[dict[str, Any]], label: str) -> None:
        nonlocal pending_sessions
        batch.extend(chunks)
        pending_sessions += 1
        if not args.quiet:
            head = chunks[0]
            print(f"  index  {head['tool']}{label}: {head.get('title') or head['doc'][:8]}"
                  f" ({len(chunks)} chunk{'s' if len(chunks) != 1 else ''})")
        if len(batch) >= _ARCHIVE_BATCH:
            flush()

    for path, chunks, problem in iter_archive_documents(args.from_archive):
        if problem == "empty":
            result.skipped += 1
            continue
        if chunks is None:
            print(f"FAILED   {path.name}: {problem}", file=sys.stderr)
            result.failed += 1
            continue
        archived_sessions.add(chunks[0]["session_id"])
        add(chunks, "")
    if args.recovered is not None:
        for chunks in iter_recovered_documents(args.recovered, skip_sessions=archived_sessions):
            add(chunks, " (recovered)")
    flush()
    if not args.quiet:
        print(f"waiting for Meilisearch to apply {len(enqueued)} batches ...")
    failed = wait_for_tasks(client, list(enqueued))
    for uid, (sessions, chunk_count) in enqueued.items():
        if uid in failed:
            print(f"error: batch {uid} ({sessions} sessions) {failed[uid]}", file=sys.stderr)
            result.failed += sessions
        else:
            result.indexed += sessions
            result.chunks += chunk_count
    return result


def _index_all_tools(
    tools: dict[str, _AdapterShim],
    index: Any,
    client: Any,
    args: Any,
    *,
    known_state: dict[str, tuple[float, int]] | None = None,
) -> Any:
    """Run one indexing pass across all selected tools."""
    from ocf.indexers.meilisearch import IndexResult, index_documents, make_chunk_documents

    result = IndexResult()

    for tool_name, tool in tools.items():
        try:
            sources = tool.discover()
        except Exception:
            continue

        tool_docs: list[dict[str, Any]] = []
        tool_sessions = 0

        for src in sources:
            src_key = str(src)

            # Delta detection: skip unchanged files
            if known_state is not None:
                try:
                    st = src.stat()
                    current = (st.st_mtime, st.st_size)
                except OSError:
                    result.failed += 1
                    continue
                if known_state.get(src_key) == current:
                    result.skipped += 1
                    continue

            # Export + build the chunk documents
            try:
                doc = tool.adapter.export_one(src, validate=False)
            except SkipExport:
                result.skipped += 1
                if known_state is not None:
                    try:
                        st = src.stat()
                        known_state[src_key] = (st.st_mtime, st.st_size)
                    except OSError:
                        pass
                continue
            except Exception as exc:
                if not args.quiet:
                    print(f"FAILED   {src.name}: {exc}", file=sys.stderr)
                result.failed += 1
                continue

            try:
                doc_key = tool.adapter.ocf_filename_for(src).removesuffix(".ocf.json")
                chunks = make_chunk_documents(doc, tool_name, doc_key=doc_key)
            except Exception as exc:
                if not args.quiet:
                    print(f"FAILED   {src.name} (render): {exc}", file=sys.stderr)
                result.failed += 1
                continue
            tool_docs.extend(chunks)
            tool_sessions += 1

            # Track state for delta detection
            if known_state is not None:
                try:
                    st = src.stat()
                    known_state[src_key] = (st.st_mtime, st.st_size)
                except OSError:
                    pass

            if not args.quiet:
                title = chunks[0].get("title") or chunks[0]["session_id"][:8]
                print(f"  index  {tool_name}: {title} ({len(chunks)} chunks)")

        # Push per tool so one bad document doesn't kill the whole batch
        if tool_docs:
            try:
                index_documents(index, tool_docs, client=client)
                result.indexed += tool_sessions
                result.chunks += len(tool_docs)
            except Exception as exc:
                print(
                    f"error: push failed for {tool_name}: {exc}",
                    file=sys.stderr,
                )
                result.failed += tool_sessions

    return result


def _cmd_watch(args: argparse.Namespace) -> int:
    import time

    watcher_cls = WATCHERS[args.tool]
    watcher = watcher_cls()
    state = WatchState()

    # Initial snapshot is the baseline — we don't fire session_started
    # for sessions that already exist when the watcher starts (or every
    # cold start would alarm-flood with all 350 cursor composers as
    # "new"), and we also pre-mark the empty-composer warning slots so
    # ghost-session alerts are only emitted for composers that go ghost
    # *during this watch run*, not for historical leftovers. For
    # non-empty composers we seed state.last_totals so the first
    # message_appended event reports a true delta against the baseline,
    # not a raw total.
    prev = watcher.snapshot()
    for sid, sess in prev.sessions.items():
        state.seen_session_started.add(sid)
        state.fired_30min_warning.add(sid)
        state.fired_60min_warning.add(sid)
        if sess.bubble_count > 0:
            # Adapter-specific: trigger a one-time scan so totals are
            # populated for the running session. Cursor watcher exposes
            # the helper as a public-ish private method.
            try:
                u, a, t, ti, to = watcher._scan_delta_bubbles(sid, 0)  # noqa: SLF001
                state.last_totals[sid] = {
                    "user": u, "assistant": a, "tools": t,
                    "tokens_in": ti, "tokens_out": to,
                }
            except Exception:
                pass

    if args.no_ui:
        return _watch_loop_plain(watcher, prev, state, args.interval)
    return _watch_loop_rich(watcher, prev, state, args.interval)


def _watch_loop_plain(watcher, prev, state, interval: float) -> int:
    import time
    # Force line-buffered stdout: in --no-ui we typically pipe to tee
    # / a file, where Python's default block-buffering hides events
    # until many KB have accumulated. Flush every line keeps tail -f
    # honest.
    try:
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]
    except Exception:
        pass
    print(
        f"watching {watcher.name}: {len(prev.sessions)} sessions baseline; "
        f"polling every {interval}s. Ctrl+C to stop.",
        file=sys.stderr,
        flush=True,
    )
    try:
        while True:
            time.sleep(interval)
            current = watcher.snapshot()
            for ev in watcher.diff(prev, current, state):
                ts = ev.timestamp.strftime("%H:%M:%S")
                title = f' "{ev.title}"' if ev.title else ""
                print(
                    f"{ts}  {ev.severity:<7}  {ev.kind:<17}  "
                    f"{ev.session_id[:8]}{title}  {ev.detail or ''}",
                    flush=True,
                )
            prev = current
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr, flush=True)
        return 0


def _watch_loop_rich(watcher, prev, state, interval: float) -> int:
    import time
    from rich.live import Live
    from ocf.watchers.rich_ui import WatchUI, get_console

    ui = WatchUI(adapter_name=watcher.name)
    console = get_console()

    try:
        with Live(
            ui.render(prev),
            console=console,
            refresh_per_second=4,
            screen=True,
        ) as live:
            while True:
                time.sleep(interval)
                current = watcher.snapshot()
                events = list(watcher.diff(prev, current, state))
                ui.push(events)
                live.update(ui.render(current))
                prev = current
    except KeyboardInterrupt:
        return 0


__all__ = ["main"]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
