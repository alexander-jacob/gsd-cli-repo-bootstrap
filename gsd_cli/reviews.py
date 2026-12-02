"""Find GSD cross-AI review runs and the state of their reviewers."""

import glob
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config
from .review_streams import Candidate, claude_candidates, opencode_candidates, prompt_digest

STALL = timedelta(minutes=10)
START_MARGIN = timedelta(minutes=1)
STUB_MARKERS = ("review did not run: prompt exceeds", "failed or returned empty output")
MODEL_SUFFIX = re.compile(r"\s*\([^()]*\)\s*$")


@dataclass
class Reviewer:
    name: str
    cli: str | None
    model: str | None
    state: str  # "waiting" | "running" | "stalled" | "done" | "failed"
    report: Path | None
    error: Path | None
    candidate: Candidate | None = None


@dataclass
class ReviewRun:
    key: str
    kind: str  # "live" | "stale" | "past"
    phase: str | None
    started: datetime
    directory: Path
    reviewers: list[Reviewer]
    reviews_md: Path | None = None


def temp_root() -> Path:
    return Path(os.environ.get("TMPDIR") or "/tmp")


def git_root(root: Path) -> Path:
    try:
        result = config.git(root, "rev-parse", "--show-toplevel")
    except OSError:
        return root
    top = result.stdout.strip()
    return Path(top) if result.returncode == 0 and top else root


def moment(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)


def read_review_config(root: Path) -> dict | None:
    """The `review` object of the effective config, or None when unusable."""
    try:
        review = config.read_json(root / ".planning" / "config.json").get("review")
    except (config.ConfigError, OSError):
        return None
    instances = review.get("reviewer_instances") if isinstance(review, dict) else None
    if not isinstance(instances, dict):
        return None
    defaults = review.get("default_reviewers")
    defaults = [n for n in defaults if isinstance(n, str)] if isinstance(defaults, list) else []
    return {"instances": {k: v for k, v in instances.items() if isinstance(v, dict)}, "defaults": defaults}


def plan_ids(directory: Path) -> list[str]:
    try:
        text = (directory / ".plans-manifest.md").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    return [m.group(1) for m in re.finditer(r"^- (\S+)\s*$", text, re.MULTILINE)]


def file_names(directory: Path) -> list[str]:
    names = set()
    for entry in directory.iterdir():
        found = re.fullmatch(r"gsd-review-lane-result-(.+)\.json|gsd-review-(.+)\.(?:md|err)", entry.name)
        if found:
            names.add(found.group(1) or found.group(2))
    return sorted(names)


def expected_names(directory: Path, review: dict | None) -> list[str]:
    from_files = file_names(directory)
    if review is None:
        return [n for n in from_files if n.endswith("-review")]
    names = list(dict.fromkeys(review["defaults"]))
    names += [n for n in from_files if n not in names]
    return [n for n in names if n in review["instances"]]


def read_lane(directory: Path, name: str) -> dict | None:
    try:
        data = json.loads((directory / f"gsd-review-lane-result-{name}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def lane_model(lane: dict | None) -> str | None:
    model = (lane or {}).get("model")
    value = model.get("value") if isinstance(model, dict) else None
    return value if isinstance(value, str) and value else None


def same_model(left: str | None, right: str | None) -> bool:
    return left is not None and right is not None and \
        MODEL_SUFFIX.sub("", left) == MODEL_SUFFIX.sub("", right)


def match_candidates(reviewers: list[Reviewer], candidates: list[Candidate]) -> None:
    for candidate in sorted(candidates, key=lambda c: c.start):
        for reviewer in reviewers:
            if reviewer.candidate is None and reviewer.cli == candidate.cli \
                    and same_model(reviewer.model, candidate.model):
                reviewer.candidate = candidate
                break


def reviewer_state(reviewer: Reviewer, lane: dict | None, now: datetime) -> str:
    stub = False
    if reviewer.report is not None:
        stub = any(m in reviewer.report.read_text(encoding="utf-8", errors="replace")
                   for m in STUB_MARKERS)
    if stub or (lane is not None and lane.get("ok") is False):
        return "failed"
    if reviewer.report is not None:
        return "done"
    if lane is not None:
        return "failed"
    if reviewer.candidate is not None:
        return "running" if now - reviewer.candidate.updated <= STALL else "stalled"
    return "waiting"


def owns_plans(root: Path, ids: list[str]) -> bool:
    if not ids:
        return False
    phases = glob.escape(str(root / ".planning" / "phases"))
    return all(glob.glob(f"{phases}/{glob.escape(i.rsplit('-', 1)[0])}-*/{glob.escape(i)}-PLAN.md")
               for i in ids)


def run_window(directory: Path) -> tuple[datetime, datetime, datetime]:
    """(started, newest file mtime, lookup bound) of a temp run."""
    manifest = directory / ".plans-manifest.md"
    started = moment(manifest if manifest.exists() else directory / "gsd-review-prompt.md")
    newest = max(moment(entry) for entry in directory.iterdir())
    return started, newest, newest + STALL


def fetch_candidates(top: Path, windows: list[tuple[datetime, datetime]]) -> list[Candidate]:
    """Candidates of both CLIs that started inside any (since, until) window."""
    since, until = min(w[0] for w in windows), max(w[1] for w in windows)
    return (claude_candidates(top, since, until, windows)
            + opencode_candidates(top, since, None, until, windows))


def read_run(directory: Path, root: Path, review: dict | None, pool: list[Candidate],
             now: datetime) -> ReviewRun | None:
    """Evaluate one temp run against already fetched candidates; None when it does not
    belong to this project. Raises OSError when it cannot be read."""
    prompt = (directory / "gsd-review-prompt.md").read_text(encoding="utf-8", errors="replace")
    started, newest, until = run_window(directory)
    ids = plan_ids(directory)
    phase = ids[0].rsplit("-", 1)[0] if ids else None
    instances = review["instances"] if review else {}
    reviewers, lanes = [], {}
    for name in expected_names(directory, review):
        lane = lanes[name] = read_lane(directory, name)
        report, error = directory / f"gsd-review-{name}.md", directory / f"gsd-review-{name}.err"
        reviewers.append(Reviewer(
            name, instances.get(name, {}).get("cli"),
            lane_model(lane) or instances.get(name, {}).get("model"), "waiting",
            report if report.exists() else None, error if error.exists() else None))
    digest, since = prompt_digest(prompt), started - START_MARGIN
    match_candidates(reviewers, [c for c in pool if c.digest == digest and since <= c.start <= until])
    if not any(r.candidate for r in reviewers) and not owns_plans(root, ids):
        return None
    for reviewer in reviewers:
        reviewer.state = reviewer_state(reviewer, lanes[reviewer.name], now)
    activity = max([newest] + [r.candidate.updated for r in reviewers if r.candidate])
    active = any(r.state in ("waiting", "running") for r in reviewers) and now - activity <= STALL
    return ReviewRun(directory.name, "live" if active else "stale", phase, started, directory, reviewers)


def scan_live(root: Path, now: datetime | None = None) -> list[ReviewRun]:
    now = now or datetime.now(timezone.utc)
    directories, windows = [], []
    try:
        found = sorted(temp_root().glob("gsd-review-*"))
    except OSError:
        return []
    for directory in found:
        try:
            if directory.is_dir() and (directory / "gsd-review-prompt.md").is_file():
                started, _, until = run_window(directory)
                windows.append((started - START_MARGIN, until))
                directories.append(directory)
        except OSError:
            continue
    if not directories:
        return []
    review = read_review_config(root)
    top = git_root(root)
    pool = fetch_candidates(top, windows)
    runs = []
    for directory in directories:
        try:
            run = read_run(directory, root, review, pool, now)
        except OSError:
            continue
        if run is not None:
            runs.append(run)
    return sorted(runs, key=lambda r: r.started, reverse=True)


def refresh(run: ReviewRun, root: Path, now: datetime | None = None) -> ReviewRun:
    """Re-evaluate one run. A run that no longer belongs here or whose directory is gone
    is returned as "stale" (Task 4 hands vanished runs over to past runs)."""
    now = now or datetime.now(timezone.utc)
    try:
        started, _, until = run_window(run.directory)
        pool = fetch_candidates(git_root(root), [(started - START_MARGIN, until)])
        again = read_run(run.directory, root, read_review_config(root), pool, now)
    except OSError:
        again = None
    if again is None:
        run.kind = "stale"
        return run
    return again
