"""Fabricated reviewer logs for the review stream tests."""

import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path


def stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def claude_review_log(home, cwd, session_id, start, model, prompt, blocks=(), *, entrypoint="sdk-cli"):
    """Write a Claude log: the user prompt, then one assistant record per block
    (each a content block dict as Claude Code records it)."""
    folder = Path(home) / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    base = {"cwd": str(cwd), "sessionId": session_id, "entrypoint": entrypoint}
    records = [{**base, "type": "user", "timestamp": stamp(start),
                "message": {"role": "user", "content": prompt}}]
    for index, block in enumerate(blocks, 1):
        records.append(assistant_record(base, start + timedelta(seconds=index), model, block, index))
    path = folder / f"{session_id}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def assistant_record(base, moment, model, block, number):
    return {**base, "type": "assistant", "uuid": f"u{number}", "timestamp": stamp(moment),
            "message": {"role": "assistant", "model": model, "content": [block]}}


def append_claude(path, record_or_text, *, newline=True):
    """Append a record (dict, JSON-encoded) or raw text to a Claude log."""
    text = record_or_text if isinstance(record_or_text, str) else json.dumps(record_or_text)
    with open(path, "ab") as handle:
        handle.write(text.encode("utf-8") + (b"\n" if newline else b""))


def opencode_db_fixture(path):
    """Create an opencode database with only the tables the readers query."""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, parent_id TEXT, model TEXT,
                              time_created INTEGER, time_updated INTEGER);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
                              time_updated INTEGER, data TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
                           time_created INTEGER, time_updated INTEGER, data TEXT);
    """)
    conn.commit()
    return conn


def add_opencode_session(conn, sid, directory, model, created_ms, prompt, *, parent_id=None):
    """Insert a session whose first message is the user prompt as a text part."""
    conn.execute("INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
                 (sid, str(directory), parent_id, json.dumps(model) if isinstance(model, dict) else model,
                  created_ms, created_ms))
    add_part(conn, sid, f"{sid}-user", f"{sid}-prompt", {"type": "text", "text": prompt},
             created_ms, role="user")


def add_part(conn, sid, message_id, part_id, data, t_ms, role="assistant"):
    """Insert or replace a part (creating its message if needed) at time t_ms."""
    conn.execute("INSERT OR IGNORE INTO message VALUES (?, ?, ?, ?, ?)",
                 (message_id, sid, t_ms, t_ms, json.dumps({"role": role})))
    created = conn.execute("SELECT time_created FROM part WHERE id = ?", (part_id,)).fetchone()
    conn.execute("INSERT OR REPLACE INTO part VALUES (?, ?, ?, ?, ?, ?)",
                 (part_id, message_id, sid, created[0] if created else t_ms, t_ms, json.dumps(data)))
    conn.execute("UPDATE session SET time_updated = max(time_updated, ?) WHERE id = ?", (t_ms, sid))
    conn.commit()


def temp_run(tmpdir, suffix, *, prompt, plan_ids, reports={}, errors={}, lane_results={}, lane_texts={}):
    """Create a GSD review run directory ``gsd-review-<suffix>`` under tmpdir. ``lane_texts``
    writes raw lane-result files, e.g. "" for the empty file the shell redirect creates
    when a lane starts."""
    run = Path(tmpdir) / f"gsd-review-{suffix}"
    run.mkdir(parents=True, exist_ok=True)
    (run / "gsd-review-prompt.md").write_text(prompt, encoding="utf-8")
    manifest = "".join(f"- {plan}\n" for plan in plan_ids)
    (run / ".plans-manifest.md").write_text(
        f"## Plan Coverage Manifest\n\nTotal plans: {len(plan_ids)}\n\n{manifest}", encoding="utf-8")
    for name, text in reports.items():
        (run / f"gsd-review-{name}.md").write_text(text, encoding="utf-8")
    for name, text in errors.items():
        (run / f"gsd-review-{name}.err").write_text(text, encoding="utf-8")
    for name, result in lane_results.items():
        (run / f"gsd-review-lane-result-{name}.json").write_text(json.dumps(result), encoding="utf-8")
    for name, text in lane_texts.items():
        (run / f"gsd-review-lane-result-{name}.json").write_text(text, encoding="utf-8")
    return run
