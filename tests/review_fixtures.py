"""Fabricated reviewer logs for the review stream tests."""

import json
import re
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
