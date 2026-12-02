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
    cwd: str | None = None  # the checkout the session ran in


def prompt_digest(text: str) -> str:
    """Hash of a prompt that ignores the stdin "-" line and whitespace layout."""
    lines = text.strip().splitlines()
    if lines and lines[0].strip() == "-":
        lines = lines[1:]
    return hashlib.sha256(" ".join("\n".join(lines).split()).encode("utf-8")).hexdigest()


HEAD_RECORDS = 200
_opencode_prompts: dict[tuple, str | None] = {}
_heads: dict[Path, tuple] = {}
_log_digests: dict[Path, str] = {}
_parses: dict[Path, tuple[tuple[int, int], tuple[str | None, datetime]]] = {}


def read_head(log: Path) -> tuple | None:
    """(cwd, entrypoint, first timestamp, whether the first prompt is a review request)
    from the start of a log, or None when they are not all found within the first records.
    The prompt text itself (often ~200 KB) is not kept; see log_digest."""
    if log not in _heads:
        head = scan_head(log)
        if head is None:
            return None
        _heads[log] = (*head[:3], is_review_prompt(head[3]))
    return _heads[log]


def log_digest(log: Path) -> str | None:
    """prompt_digest of a log's first prompt, read again on first use and then cached."""
    if log not in _log_digests:
        head = scan_head(log)
        if head is None:
            return None
        _log_digests[log] = prompt_digest(head[3])
    return _log_digests[log]


def scan_head(log: Path) -> tuple | None:
    """(cwd, entrypoint, first timestamp, first user prompt) or None; uncached."""
    cwd = entrypoint = start = prompt = None
    try:
        with open(log, "rb") as handle:
            for number, raw in enumerate(handle):
                if number >= HEAD_RECORDS:
                    break
                try:
                    record = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                cwd = cwd or (record["cwd"] if isinstance(record.get("cwd"), str) else None)
                entrypoint = entrypoint or record.get("entrypoint")
                start = start or parse_timestamp(record.get("timestamp"))
                if prompt is None and record.get("type") == "user" \
                        and isinstance(record.get("message"), dict):
                    prompt = prompt_text(record)
                if None not in (cwd, entrypoint, start, prompt):
                    break
    except OSError:
        return None
    if None in (cwd, entrypoint, start, prompt):
        return None
    return cwd, entrypoint, start, prompt


def parse_log(log: Path, stat: os.stat_result) -> tuple[str | None, datetime] | None:
    key = (stat.st_size, stat.st_mtime_ns)
    cached = _parses.get(log)
    if cached and cached[0] == key:
        return cached[1]
    records = read_jsonl(log)
    times = [t for t in (parse_timestamp(r.get("timestamp")) for r in records) if t]
    if not times:
        return None
    model, _ = most_common([
        r["message"]["model"] for r in records
        if r.get("type") == "assistant" and isinstance(r.get("message"), dict)
        and isinstance(r["message"].get("model"), str) and r["message"]["model"] != "<synthetic>"
    ])
    _parses[log] = (key, (model, times[-1]))
    return _parses[log][1]


def in_windows(start: datetime, windows) -> bool:
    return windows is None or any(low <= start <= high for low, high in windows)


def claude_candidates(git_root: Path | None, since: datetime, until: datetime | None = None,
                      windows: list[tuple[datetime, datetime]] | None = None,
                      digests: set[str] | None = None) -> list[Candidate]:
    """Review sessions run in `git_root` that started in the window; with `digests`,
    sessions run in any directory whose prompt digest is one of them (another checkout
    of the same repository may have run the review)."""
    projects = Path.home() / ".claude" / "projects"
    if digests is None:
        logs = sorted((projects / re.sub(r"[^A-Za-z0-9]", "-", str(git_root))).glob("*.jsonl"))
    elif digests:
        logs = sorted(projects.glob("*/*.jsonl"))
    else:
        return []
    found = []
    for log in logs:
        try:
            stat = log.stat()
        except OSError:
            continue
        if datetime.fromtimestamp(stat.st_mtime, timezone.utc) < since:
            continue  # last written before `since`, so it cannot have started after it
        head = read_head(log)
        if head is None:
            continue
        cwd, entrypoint, start, review = head
        if (digests is None and cwd != str(git_root)) or entrypoint != "sdk-cli" or not review \
                or start < since or (until is not None and start > until) \
                or not in_windows(start, windows):
            continue
        digest = log_digest(log)
        if not digest or (digests is not None and digest not in digests):
            continue
        parsed = parse_log(log, stat)
        if parsed:
            found.append(Candidate("claude", log.stem, parsed[0], start, parsed[1], digest, log, cwd))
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
                restarted = os.fstat(handle.fileno()).st_size < self.offset
                if restarted:  # the log was replaced by a shorter one: read it afresh
                    self.offset, self.blocks, self.updated = 0, [], None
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
        return restarted or len(self.blocks) > before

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
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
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


def opencode_candidates(git_root: Path | None, since: datetime, db: Path | None = None,
                        until: datetime | None = None,
                        windows: list[tuple[datetime, datetime]] | None = None,
                        digests: set[str] | None = None) -> list[Candidate]:
    """Root sessions run in `git_root` that started in the window; with `digests`, those
    run in any directory whose prompt digest is one of them."""
    if digests is not None and not digests:
        return []
    db = db or opencode_db()
    if not db.exists():
        return []
    found = []
    conn = None
    try:
        conn = open_read_only(db)
        limit = None if until is None else int(until.timestamp() * 1000)
        here = str(git_root) if digests is None else None
        sessions = conn.execute(
            "SELECT id, model, time_created, time_updated, directory FROM session "
            "WHERE (? IS NULL OR directory = ?) AND parent_id IS NULL AND time_created >= ? "
            "AND (? IS NULL OR time_created <= ?) ORDER BY time_created",
            (here, here, int(since.timestamp() * 1000), limit, limit)).fetchall()
        for sid, model, created, updated, directory in sessions:
            start, end = from_millis(created), from_millis(updated)
            if start is None or end is None or not in_windows(start, windows):
                continue
            key = (str(db), sid, created)
            if key not in _opencode_prompts:
                prompt = first_text(conn, sid)
                if prompt is None:
                    continue  # prompt not written yet; look again next time
                _opencode_prompts[key] = prompt_digest(prompt) if is_review_prompt(prompt) else None
            digest = _opencode_prompts[key]
            if digest is not None and (digests is None or digest in digests):
                found.append(Candidate("opencode", sid, model_name(model), start, end, digest, db,
                                       directory if isinstance(directory, str) else None))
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
