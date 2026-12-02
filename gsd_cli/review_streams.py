"""Find headless reviewer sessions and read their logs incrementally."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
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


def claude_candidates(git_root: Path, since: datetime) -> list[Candidate]:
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
        if not is_review_prompt(prompt) or not times or times[0] < since:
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
