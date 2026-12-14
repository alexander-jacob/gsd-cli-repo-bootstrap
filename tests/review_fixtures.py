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


def opencode2_db_fixture(path, *, with_v1=False):
    """Create an opencode 2.x database with only the columns the readers query; with_v1
    keeps the 1.x tables too, as a database migrated from 1.x does."""
    conn = opencode_db_fixture(path) if with_v1 else sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT NOT NULL, parent_id TEXT, model TEXT,
                                 time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL);
        CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                                      seq INTEGER NOT NULL, time_created INTEGER NOT NULL,
                                      time_updated INTEGER NOT NULL, data TEXT NOT NULL);
        CREATE TABLE session_part (message_id TEXT NOT NULL, session_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                                   type TEXT NOT NULL, time_created INTEGER NOT NULL,
                                   time_updated INTEGER NOT NULL, data TEXT NOT NULL,
                                   PRIMARY KEY (message_id, ordinal));
    """)
    conn.commit()
    return conn


def add_opencode2_session(conn, sid, directory, model, created_ms, prompt, *, parent_id=None):
    """Insert a 2.x session whose first message is the user prompt."""
    conn.execute("INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
                 (sid, str(directory), parent_id, json.dumps(model) if isinstance(model, dict) else model,
                  created_ms, created_ms))
    add_opencode2_message(conn, sid, f"{sid}-user", "user", 0, created_ms, {"text": prompt})


def add_opencode2_message(conn, sid, message_id, kind, seq, t_ms, data):
    """Insert or replace a session_message row at time t_ms, keeping its creation time."""
    created = conn.execute("SELECT time_created FROM session_message WHERE id = ?", (message_id,)).fetchone()
    conn.execute("INSERT OR REPLACE INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (message_id, sid, kind, seq, created[0] if created else t_ms, t_ms,
                  data if isinstance(data, str) else json.dumps(data)))
    conn.execute("UPDATE session_v2 SET time_updated = max(time_updated, ?) WHERE id = ?", (t_ms, sid))
    conn.commit()


def add_opencode2_part(conn, sid, message_id, ordinal, data, t_ms, *, seq=1):
    """Insert or replace a streamed part of an assistant message (created if needed) at t_ms."""
    if conn.execute("SELECT 1 FROM session_message WHERE id = ?", (message_id,)).fetchone() is None:
        add_opencode2_message(conn, sid, message_id, "assistant", seq, t_ms, {"content": []})
    created = conn.execute("SELECT time_created FROM session_part WHERE message_id = ? AND ordinal = ?",
                           (message_id, ordinal)).fetchone()
    kind = data.get("type", "") if isinstance(data, dict) else ""
    conn.execute("INSERT OR REPLACE INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (message_id, sid, ordinal, kind, created[0] if created else t_ms, t_ms,
                  data if isinstance(data, str) else json.dumps(data)))
    conn.execute("UPDATE session_v2 SET time_updated = max(time_updated, ?) WHERE id = ?", (t_ms, sid))
    conn.commit()
