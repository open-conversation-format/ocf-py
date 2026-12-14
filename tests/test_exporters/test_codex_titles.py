"""Codex titles from state_<n>.sqlite when session_index.jsonl lacks the thread."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from ocf.exporters.codex import CodexAdapter, find_state_db, load_thread_names

TID = "01a20d4d-deca-7622-989f-2ec2722c2610"


def _rollout(path: Path, thread_name: str | None = None) -> Path:
    ts = "2026-11-24T11:25:36.000Z"
    events = [
        {"timestamp": ts, "type": "session_meta",
         "payload": {"id": TID, "timestamp": ts, "cwd": "/home/u/TinyLLM", "history_mode": "paginated"}},
        {"timestamp": ts, "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hi"}]}},
        {"timestamp": ts, "type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Hello"}]}},
    ]
    if thread_name:
        events.append({"timestamp": ts, "type": "event_msg",
                       "payload": {"type": "thread_name_updated", "thread_name": thread_name}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return path


def _state_db(path: Path, rows: list[tuple[str, str | None, str | None]]) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, title TEXT, name TEXT)")
    con.executemany("INSERT INTO threads (id, title, name) VALUES (?, ?, ?)",
                    [(tid, title, name) for tid, name, title in rows])
    con.commit()
    con.close()
    return path


def _adapter(tmp_path: Path, db: Path) -> CodexAdapter:
    return CodexAdapter(session_index_path_override=tmp_path / "missing-index.jsonl",
                        state_db_override=db)


def test_name_from_state_db_when_index_and_events_lack_it(tmp_path: Path) -> None:
    db = _state_db(tmp_path / "state_5.sqlite", [(TID, "Tiny-2.1 DOS-Fragen mit Shell", "first msg")])
    src = _rollout(tmp_path / "s" / f"rollout-2026-11-24T12-25-36-{TID}.jsonl")
    adapter = _adapter(tmp_path, db)
    assert adapter.export_one(src)["conversation"]["title"] == "Tiny-2.1 DOS-Fragen mit Shell"
    assert adapter.session_info(src).title == "Tiny-2.1 DOS-Fragen mit Shell"


def test_rollout_event_still_wins_over_state_db(tmp_path: Path) -> None:
    db = _state_db(tmp_path / "state_5.sqlite", [(TID, "From DB", None)])
    src = _rollout(tmp_path / "s" / f"rollout-x-{TID}.jsonl", thread_name="From event")
    assert _adapter(tmp_path, db).export_one(src)["conversation"]["title"] == "From event"


def test_without_name_the_first_line_of_title_is_clipped(tmp_path: Path) -> None:
    long_first_message = "These are rough ideas " + "x" * 200 + "\nsecond paragraph"
    names = load_thread_names(_state_db(tmp_path / "s.sqlite", [
        (TID, None, long_first_message), ("other", "", "Short question?"), ("empty", None, None)]))
    assert names[TID].startswith("These are rough ideas") and names[TID].endswith("...")
    assert len(names[TID]) == 100
    assert names["other"] == "Short question?"
    assert "empty" not in names


def test_find_state_db_takes_the_newest_version(tmp_path: Path) -> None:
    for name in ("state_4.sqlite", "state_5.sqlite", "state_5.sqlite-wal", "logs_2.sqlite"):
        (tmp_path / name).write_bytes(b"")
    assert find_state_db(tmp_path) == tmp_path / "state_5.sqlite"
    assert find_state_db(tmp_path / "missing") is None
