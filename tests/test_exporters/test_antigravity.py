"""Google Antigravity brain transcripts (structure as written by agy 1.5 under ACP)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ocf.core.schema import validate
from ocf.exporters._base import SkipExport
from ocf.exporters.antigravity import (
    AntigravityAdapter,
    antigravity_app_dirs,
    convert_transcript,
)

CID = "3b003a25-5ec0-4ddb-9e9f-12f032690200"

WRAPPED = (
    "<USER_REQUEST>\n<t3_code_instructions>\n## Harness rules\nRun <cmd>ls</cmd> first.\n"
    "</t3_code_instructions>\n\n<user_request>\nLege notes.md an\n</user_request>"
    "<runtime_info>\nYou run in T3 Code.\n</runtime_info>\n</USER_REQUEST>\n"
    "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-14T12:31:15Z.\n</ADDITIONAL_METADATA>\n"
    "<USER_SETTINGS_CHANGE>\nModel changed to Gemini 4 Neon (High).\n</USER_SETTINGS_CHANGE>"
)

STEPS = [
    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
     "created_at": "2026-12-14T12:31:15Z", "content": WRAPPED},
    {"step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
     "created_at": "2026-12-14T12:31:15Z", "content": "<SYSTEM_MESSAGE>Subagents stopped.</SYSTEM_MESSAGE>"},
    {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
     "created_at": "2026-12-14T12:31:15Z", "model": "gemini-4-neon-high",
     "input_tokens": 13921, "cache_read_tokens": 0, "output_tokens": 251,
     "thinking": "Create the file, then list the directory.",
     "tool_calls": [{"name": "write_file", "args": {"Path": "/p/notes.md", "Content": "- a\n"}},
                    {"name": "run_command", "args": {"CommandLine": "ls -la"}}]},
    {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "DONE",
     "created_at": "2026-12-14T12:31:20Z",
     "content": "Created At: 2026-12-14T12:31:20Z\nCompleted At: 2026-12-14T12:31:21Z\nCreated file."},
    {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "DONE", "exit_code": 2,
     "created_at": "2026-12-14T12:31:23Z",
     "content": "Created At: 2026-12-14T12:31:23Z\nCompleted At: 2026-12-14T12:31:24Z\n"
                "Command exited with code 2.\n\nCommand output:\nls: cannot access"},
    {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
     "created_at": "2026-12-14T12:31:25Z", "model": "gemini-4-neon-high",
     "output_tokens": 40, "content": "Done: notes.md exists."},
]


def _app_dir(root: Path, steps: list[dict] = STEPS, name: str = "transcript_full.jsonl") -> Path:
    app = root / "antigravity-acp"
    logs = app / "brain" / CID / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / name).write_text("".join(json.dumps(s) + "\n" for s in steps), encoding="utf-8")
    return app


def _summaries(app: Path, title: str = "Notes file test") -> None:
    con = sqlite3.connect(app / "conversation_summaries.db")
    con.execute("CREATE TABLE conversation_summaries (conversation_id text, title text, "
                "preview text, step_count integer, last_modified_time datetime, "
                "workspace_uris text, parent_conversation_id text)")
    con.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)",
                (CID, title, title, 6, "2026-12-14 12:31:25+00:00",
                 '["file:///home/u/projects/higemini"]', ""))
    con.commit()
    con.close()


def test_convert_maps_steps_to_messages(tmp_path: Path) -> None:
    app = _app_dir(tmp_path)
    _summaries(app)
    src = AntigravityAdapter().discover(app)[0]
    doc = convert_transcript(src)
    assert validate(doc) == []

    conv = doc["conversation"]
    assert conv["title"] == "Notes file test"
    assert conv["project"]["name"] == "higemini"
    assert conv["project"]["description"] == "/home/u/projects/higemini"
    assert conv["default_model"] == "gemini-4-neon-high"
    assert conv["updated_at"] == "2026-12-14T12:31:25Z"

    roles = [m["message"]["role"] for m in doc["messages"]]
    assert roles == ["user", "system", "assistant", "tool", "tool", "assistant"]
    user, _, planner, wrote, ran, final = doc["messages"]
    # Harness wrappers are what the model received: kept verbatim.
    assert user["message"]["content"] == WRAPPED

    assert planner["message"]["content"] == [
        {"type": "thinking", "thinking": "Create the file, then list the directory."}]
    calls = planner["message"]["tool_calls"]
    assert [c["function"]["name"] for c in calls] == ["write_file", "run_command"]
    assert json.loads(calls[1]["function"]["arguments"]) == {"CommandLine": "ls -la"}
    assert planner["usage"] == {"input": 13921, "output": 251, "cache_read": 0}

    assert (wrote["message"]["tool_call_id"], wrote["status"], wrote["duration_ms"]) == (
        calls[0]["id"], "ok", 1000)
    assert wrote["message"]["content"] == "Created file."
    assert (ran["message"]["tool_call_id"], ran["status"]) == (calls[1]["id"], "error")
    assert final["message"]["content"] == "Done: notes.md exists."


def test_title_falls_back_to_annotation_then_first_request(tmp_path: Path) -> None:
    app = _app_dir(tmp_path)
    src = AntigravityAdapter().discover(app)[0]
    assert convert_transcript(src)["conversation"]["title"] == "Lege notes.md an"
    (app / "annotations").mkdir()
    # text-format protobuf writes non-ASCII as octal escapes
    (app / "annotations" / f"{CID}.pbtxt").write_text('title:"Notizen f\\303\\274r Tests"\n',
                                                     encoding="utf-8")
    assert convert_transcript(src)["conversation"]["title"] == "Notizen für Tests"


def test_clipped_transcript_is_the_fallback(tmp_path: Path) -> None:
    app = _app_dir(tmp_path, name="transcript.jsonl")
    (src,) = AntigravityAdapter().discover(app)
    assert src.name == "transcript.jsonl"
    assert AntigravityAdapter().ocf_filename_for(src) == f"antigravity-{CID}.ocf.json"


def test_conversation_without_dialog_is_skipped(tmp_path: Path) -> None:
    app = _app_dir(tmp_path, steps=[STEPS[1]])
    with pytest.raises(SkipExport):
        convert_transcript(AntigravityAdapter().discover(app)[0])


def test_app_dirs_include_gemini_harnesses_and_t3_code(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_HOME", str(tmp_path / "gemini"))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    (tmp_path / "t3" / "userdata" / "providers" / "antigravity" / "abc123").mkdir(parents=True)
    dirs = antigravity_app_dirs()
    assert tmp_path / "gemini" / "antigravity-cli" in dirs
    assert tmp_path / "gemini" / "antigravity-acp" in dirs
    assert (tmp_path / "t3" / "userdata" / "providers" / "antigravity" / "abc123"
            / "antigravity-acp") in dirs


def test_sync_knows_the_adapter() -> None:
    from ocf.sync.engine import build_adapters

    assert type(build_adapters(["antigravity"])["antigravity"]) is AntigravityAdapter
