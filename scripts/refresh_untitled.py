"""Write archived sessions without a title again, with the current adapters.

The sync only rewrites a session when its source changes. After an adapter
learns a new title source (2026-12: Codex titles from ``state_<n>.sqlite``),
sessions archived before stay untitled until they change. This script finds
THIS machine's sources whose archived document has no title, converts them
again and renders and indexes them, using OCF Sync's settings, manifests and
activity log (the entries show up in the app's Activity tab).

    uv run python scripts/refresh_untitled.py [--tools codex] [--apply]

Without ``--apply`` it only lists them. Run it on every machine; each one
only sees its own sources. Stop the app or service first if you want to be
sure nothing else writes at the same time (it is safe either way: atomic
writes, the newer-archive guard applies).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ocf.sync.config import SyncConfig
from ocf.sync.engine import SyncEngine


def untitled_sources(engine: SyncEngine, tools: list[str]) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    for tool in tools:
        adapter = engine.adapters.get(tool)
        if adapter is None:
            continue
        adapter.refresh()
        for src in adapter.discover():
            doc_path = engine.archive / adapter.ocf_filename_for(src)
            try:
                conv = json.loads(doc_path.read_bytes()).get("conversation") or {}
            except (OSError, ValueError):
                continue  # not archived (yet): the sync handles it
            if not conv.get("title"):
                found.setdefault(tool, []).append(src)
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tools", nargs="+", help="Default: the tools in OCF Sync's settings.")
    ap.add_argument("--apply", action="store_true", help="Write them (default: list only).")
    args = ap.parse_args(argv)

    config = SyncConfig.load()
    if config.archive is None:
        print("error: OCF Sync has no archive configured (ocf sync --archive ... --save)",
              file=sys.stderr)
        return 2
    engine = SyncEngine(config, emit=lambda a: print(a.line(), flush=True), check_updates=False)
    tools = args.tools or list(engine.adapters)
    found = untitled_sources(engine, tools)
    total = sum(len(v) for v in found.values())
    print(f"{total} archived session(s) without a title in {config.archive}")
    for tool, srcs in found.items():
        for src in srcs:
            print(f"  {tool:<16} {src.name}")
    if not total or not args.apply:
        if total:
            print("dry run; add --apply to write them again")
        return 0
    written = engine.resync(found)
    titled = sum(1 for a in written if a.title and a.title != a.doc)
    print(f"{len(written)} written, {titled} now with a title")
    return 0


if __name__ == "__main__":
    sys.exit(main())
