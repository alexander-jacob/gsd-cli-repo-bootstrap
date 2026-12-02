"""Find headless reviewer sessions and read their logs incrementally."""

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .sessions import is_review_prompt, most_common, parse_timestamp, prompt_text, read_jsonl

TOOL_TEXT_LIMIT = 120


@dataclass
class Block:
    kind: str  # "text" | "reasoning" | "tool"
    text: str
    key: str  # stable id for in-place updates


@dataclass
class Candidate:
    cli: str  # "claude" | "opencode"
    session_id: str
    model: str | None
    start: datetime
    updated: datetime
    digest: str
    source: Path  # Claude: the .jsonl; opencode: the database


def prompt_digest(text: str) -> str:
    """Hash of a prompt that ignores the stdin "-" line and whitespace layout."""
    lines = text.strip().splitlines()
    if lines and lines[0].strip() == "-":
        lines = lines[1:]
    return hashlib.sha256(re.sub(r"\s+", " ", "\n".join(lines)).strip().encode("utf-8")).hexdigest()


def claude_candidates(git_root: Path, since: datetime, until: datetime | None = None) -> list[Candidate]:
    folder = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(git_root))
    found = []
    for log in sorted(folder.glob("*.jsonl")):
        records = read_jsonl(log)
        if next((r["cwd"] for r in records if isinstance(r.get("cwd"), str)), None) != str(git_root):
            continue
        if not any(r.get("entrypoint") == "sdk-cli" for r in records):
            continue
        prompt = next((prompt_text(r) for r in records if r.get("type") == "user"), "")
        times = [t for t in (parse_timestamp(r.get("timestamp")) for r in records) if t]
        if not is_review_prompt(prompt) or not times or times[0] < since \
                or (until is not None and times[0] > until):
            continue
        model, _ = most_common([
            r["message"].get("model") for r in records
            if r.get("type") == "assistant" and isinstance(r.get("message"), dict)
            and r["message"].get("model") != "<synthetic>"
        ])
        found.append(Candidate("claude", log.stem, model, times[0], times[-1],
                               prompt_digest(prompt), log))
    return found


def tool_text(block: dict) -> str:
    values = block.get("input")
    first = next(iter(values.values()), "") if isinstance(values, dict) else ""
    return f"{block.get('name', '')} {first}"[:TOOL_TEXT_LIMIT]


class ClaudeStream:
    """Follows one Claude log, consuming only complete appended lines."""

    def __init__(self, path: Path):
        self.path = path
        self.blocks: list[Block] = []
        self.updated: datetime | None = None
        self.offset = 0

    def poll(self) -> bool:
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self.offset)
                data = handle.read()
        except OSError:
            return False
        end = data.rfind(b"\n") + 1
        before = len(self.blocks)
        position = self.offset
        for raw in data[:end].splitlines(keepends=True):
            self.read_line(raw, position)
            position += len(raw)
        self.offset += end
        return len(self.blocks) > before

    def read_line(self, raw: bytes, position: int) -> None:
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            return
        if not isinstance(record, dict):
            return
        moment = parse_timestamp(record.get("timestamp"))
        if moment and (self.updated is None or moment > self.updated):
            self.updated = moment
        if record.get("type") != "assistant":
            return
        content = (record.get("message") or {}).get("content")
        origin = record.get("uuid") or position
        for index, block in enumerate(content if isinstance(content, list) else []):
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                new = ("text", str(block.get("text", "")))
            elif kind == "thinking":
                new = ("reasoning", str(block.get("thinking", "")))
            elif kind == "tool_use":
                new = ("tool", tool_text(block))
            else:
                continue
            self.blocks.append(Block(new[0], new[1], f"{origin}:{index}"))


def opencode_db() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "opencode" / "opencode.db"


def json_object(raw) -> dict | None:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def from_millis(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def open_read_only(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)


def opencode_candidates(git_root: Path, since: datetime, db: Path | None = None,
                        until: datetime | None = None) -> list[Candidate]:
    db = db or opencode_db()
    if not db.exists():
        return []
    found = []
    conn = None
    try:
        conn = open_read_only(db)
        limit = None if until is None else int(until.timestamp() * 1000)
        sessions = conn.execute(
            "SELECT id, model, time_created, time_updated FROM session "
            "WHERE directory = ? AND parent_id IS NULL AND time_created >= ? "
            "AND (? IS NULL OR time_created <= ?) ORDER BY time_created",
            (str(git_root), int(since.timestamp() * 1000), limit, limit)).fetchall()
        for sid, model, created, updated in sessions:
            prompt = first_text(conn, sid)
            start, end = from_millis(created), from_millis(updated)
            if prompt is None or not is_review_prompt(prompt) or start is None or end is None:
                continue
            found.append(Candidate("opencode", sid, model_name(model), start, end,
                                   prompt_digest(prompt), db))
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()
    return found


def first_text(conn: sqlite3.Connection, session_id: str) -> str | None:
    rows = conn.execute("SELECT data FROM part WHERE session_id = ? ORDER BY time_created, id",
                        (session_id,))
    for (raw,) in rows:
        data = json_object(raw)
        if data and data.get("type") == "text" and isinstance(data.get("text"), str):
            return data["text"]
    return None


def model_name(raw) -> str | None:
    data = json_object(raw)
    if data and isinstance(data.get("id"), str) and isinstance(data.get("providerID"), str):
        return f"{data['providerID']}/{data['id']}"
    return None


def opencode_tool_text(data: dict) -> str:
    state = data.get("state")
    state = state if isinstance(state, dict) else {}
    values = state.get("input")
    first = next(iter(values.values()), "") if isinstance(values, dict) else ""
    return f"{data.get('tool', '')} {state.get('status', '')} {first}"[:TOOL_TEXT_LIMIT]


class OpencodeStream:
    """Follows one opencode session through a read-only database connection."""

    def __init__(self, db: Path, session_id: str):
        self.db = db
        self.session_id = session_id
        self.blocks: list[Block] = []
        self.updated: datetime | None = None
        self._conn: sqlite3.Connection | None = None
        self._last_seen = -1
        self._index: dict[str, int] = {}

    def poll(self) -> bool:
        try:
            if self._conn is None:
                self._conn = open_read_only(self.db)
            rows = self._conn.execute(
                "SELECT part.id, part.time_updated, part.data, message.data FROM part "
                "JOIN message ON message.id = part.message_id "
                "WHERE part.session_id = ? AND part.time_updated >= ? "
                "ORDER BY part.time_created, part.id", (self.session_id, self._last_seen)).fetchall()
        except sqlite3.Error:
            self.close()
            return False
        changed = False
        for part_id, time_updated, raw, message in rows:
            if isinstance(time_updated, int):
                self._last_seen = max(self._last_seen, time_updated)
                moment = from_millis(time_updated)
                if moment and (self.updated is None or moment > self.updated):
                    self.updated = moment
            changed |= self.apply(part_id, raw, message)
        return changed

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def apply(self, part_id: str, raw, message) -> bool:
        owner, data = json_object(message), json_object(raw)
        if not owner or owner.get("role") != "assistant" or not data:
            return False
        kind = data.get("type")
        if kind in ("text", "reasoning"):
            block = Block(kind, str(data.get("text", "")), part_id)
        elif kind == "tool":
            block = Block("tool", opencode_tool_text(data), part_id)
        else:
            return False
        position = self._index.get(part_id)
        if position is None:
            self._index[part_id] = len(self.blocks)
            self.blocks.append(block)
            return True
        if self.blocks[position] == block:
            return False
        self.blocks[position] = block
        return True
