"""Find GSD cross-AI review runs and the state of their reviewers."""

import glob
import json
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config
from .review_streams import (Candidate, ClaudeStream, OpencodeStream, claude_candidates, opencode_candidates,
                             prompt_digest)

STALL = timedelta(minutes=10)
IN_PROGRESS = timedelta(minutes=60)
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
    # None: no log; True: its text holds the report, or the only session of the
    # reviewer's known model; False: picked by time alone (see reviews.assign_logs).
    log_verified: bool | None = None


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


PENDING = "pending"  # lane result file exists but holds no complete JSON yet


def read_lane(directory: Path, name: str) -> dict | str | None:
    """The parsed lane result; None when there is no file; PENDING while the lane runs.
    GSD redirects the lane's output into this file, so the shell creates it empty when
    the lane starts and it only becomes valid JSON when the lane exits."""
    try:
        text = (directory / f"gsd-review-lane-result-{name}.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return PENDING
    return data if isinstance(data, dict) else {}


def lane_model(lane: dict | str | None) -> str | None:
    model = lane.get("model") if isinstance(lane, dict) else None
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


def reviewer_state(reviewer: Reviewer, lane: dict | str | None, now: datetime,
                   pending_since: datetime | None = None) -> str:
    """A report decides; else an in-progress lane (PENDING, started at `pending_since`) runs
    for up to IN_PROGRESS; else a finished lane without a report failed; else the session."""
    stub = reviewer.report is not None and has_stub_marker(reviewer.report)
    if stub or (isinstance(lane, dict) and lane.get("ok") is False):
        return "failed"
    if reviewer.report is not None:
        return "done"
    if lane == PENDING and pending_since is not None:
        return "running" if now - pending_since <= IN_PROGRESS else "stalled"
    if isinstance(lane, dict):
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


def fetch_candidates(windows: list[tuple[datetime, datetime]], digests: set[str]) -> list[Candidate]:
    """Candidates of both CLIs, from any checkout, that started inside any (since, until)
    window with one of the temp runs' prompt digests: a sibling checkout of the same
    repository may have run the review, and the digest proves which run it belongs to."""
    since, until = min(w[0] for w in windows), max(w[1] for w in windows)
    return (claude_candidates(None, since, until, windows, digests)
            + opencode_candidates(None, since, None, until, windows, digests))


def run_digest(directory: Path) -> str:
    """Raises OSError when the prompt cannot be read."""
    return prompt_digest((directory / "gsd-review-prompt.md").read_text(encoding="utf-8", errors="replace"))


def read_run(directory: Path, root: Path, review: dict | None, pool: list[Candidate],
             now: datetime, top: Path | None = None) -> ReviewRun | None:
    """Evaluate one temp run against already fetched candidates; None when it does not
    belong to this project. Raises OSError when it cannot be read."""
    digest = run_digest(directory)
    started, newest, until = run_window(directory)
    ids = plan_ids(directory)
    phase = ids[0].rsplit("-", 1)[0] if ids else None
    instances = review["instances"] if review else {}
    reviewers, lanes, pending = [], {}, {}
    for name in expected_names(directory, review):
        lane = lanes[name] = read_lane(directory, name)
        if lane == PENDING:
            pending[name] = moment(directory / f"gsd-review-lane-result-{name}.json")
        report, error = directory / f"gsd-review-{name}.md", directory / f"gsd-review-{name}.err"
        reviewers.append(Reviewer(
            name, instances.get(name, {}).get("cli"),
            lane_model(lane) or instances.get(name, {}).get("model"), "waiting",
            report if report.exists() else None, error if error.exists() else None))
    since = started - START_MARGIN
    match_candidates(reviewers, [c for c in pool if c.digest == digest and since <= c.start <= until])
    here = str(top or git_root(root))
    if not any(r.candidate and r.candidate.cwd == here for r in reviewers) and not owns_plans(root, ids):
        return None  # neither a session in this checkout nor this project's plans
    for reviewer in reviewers:
        reviewer.state = reviewer_state(reviewer, lanes[reviewer.name], now, pending.get(reviewer.name))
    activity = max([newest] + [r.candidate.updated for r in reviewers if r.candidate])
    lane_running = any(now - since <= IN_PROGRESS for since in pending.values())
    active = any(r.state in ("waiting", "running") for r in reviewers) \
        and (now - activity <= STALL or lane_running)
    return ReviewRun(directory.name, "live" if active else "stale", phase, started, directory, reviewers)


def scan_live(root: Path, now: datetime | None = None) -> list[ReviewRun]:
    now = now or datetime.now(timezone.utc)
    directories, windows, digests = [], [], set()
    try:
        found = sorted(temp_root().glob("gsd-review-*"))
    except OSError:
        return []
    for directory in found:
        try:
            if directory.is_dir() and (directory / "gsd-review-prompt.md").is_file():
                started, _, until = run_window(directory)
                digests.add(run_digest(directory))
                windows.append((started - START_MARGIN, until))
                directories.append(directory)
        except OSError:
            continue
    if not directories:
        return []
    review = read_review_config(root)
    top = git_root(root)
    pool = fetch_candidates(windows, digests)
    runs = []
    for directory in directories:
        try:
            run = read_run(directory, root, review, pool, now, top)
        except OSError:
            continue
        if run is not None:
            runs.append(run)
    return sorted(runs, key=lambda r: r.started, reverse=True)


STUB_HEAD = 4096
_CACHE: dict = {}


def cached(path: Path, tag: str, loader):
    """loader(path) memoised on the file's (size, mtime_ns); raises OSError like stat."""
    stat = path.stat()
    key, slot = (stat.st_size, stat.st_mtime_ns), (str(path), tag)
    hit = _CACHE.get(slot)
    if hit is not None and hit[0] == key:
        return hit[1]
    value = loader(path)
    if len(_CACHE) > 4000:
        _CACHE.clear()
    _CACHE[slot] = (key, value)
    return value


def has_stub_marker(path: Path) -> bool:
    def load(file: Path) -> bool:
        with open(file, "rb") as handle:
            head = handle.read(STUB_HEAD).decode("utf-8", errors="replace")
        return any(m in head for m in STUB_MARKERS)
    return cached(path, "stub", load)


def cached_lane_model(directory: Path, name: str) -> str | None:
    path = directory / f"gsd-review-lane-result-{name}.json"
    try:
        return cached(path, "lane", lambda p: lane_model(read_lane(p.parent, name)))
    except FileNotFoundError:
        return None


def stamp_time(name: str) -> datetime | None:
    match = PAST_NAME.fullmatch(name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


PAST_NAME = re.compile(r"(\d{8}T\d{6}Z)-(gsd-review-\w+)")
ATTACH_WINDOW = timedelta(hours=1)


@dataclass
class Listing:
    phase: str | None
    fell_back: bool
    live: list[ReviewRun]
    stale: list[ReviewRun]
    past: list[ReviewRun]


def normalise_phase(phase: str) -> str:
    head, dot, rest = str(phase).strip().partition(".")
    return head.zfill(2) + dot + rest


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def frontmatter(text: str) -> dict:
    """Parse the leading `---` block: scalars, `[a, b]` lists and one level of maps."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    data: dict = {}
    current: dict | None = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, _, value = line.strip().partition(":")
        key, value = unquote(key), value.strip()
        if line[0] in " \t" and current is not None:
            current[key] = unquote(value)
        elif value == "":
            current = data[key] = {}
        else:
            current = None
            if value.startswith("[") and value.endswith("]"):
                data[key] = [unquote(v) for v in value[1:-1].split(",") if v.strip()]
            else:
                data[key] = unquote(value)
    return data


def current_phase(root: Path) -> str | None:
    try:
        text = (root / ".planning" / "STATE.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    value = frontmatter(text).get("current_phase")
    return value if isinstance(value, str) and value else None


def phase_dir(root: Path, phase: str) -> Path | None:
    name = glob.escape(normalise_phase(phase))
    phases = root / ".planning" / "phases"
    try:
        for pattern in (f"{name}-*", name):
            for found in sorted(phases.glob(pattern)):
                if found.is_dir():
                    return found
    except OSError:
        return None
    return None


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), value.strip())
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def reviews_md_of(directory: Path) -> tuple[Path, dict, datetime] | None:
    """The phase's REVIEWS.md with its frontmatter and review time."""
    try:
        path = next(iter(sorted(directory.glob("*-REVIEWS.md"))), None)
        if path is None:
            return None

        def load(file: Path) -> tuple[dict, datetime]:
            meta = frontmatter(file.read_text(encoding="utf-8", errors="replace"))
            return meta, parse_time(meta.get("reviewed_at")) or moment(file)

        meta, when = cached(path, "reviews", load)
        return path, meta, when
    except OSError:
        return None


def past_reviewers(directory: Path, review: dict | None, models: dict) -> list[Reviewer]:
    instances = review["instances"] if review else {}
    reviewers = []
    for name in expected_names(directory, review):
        report, error = directory / f"gsd-review-{name}.md", directory / f"gsd-review-{name}.err"
        report, error = (report if report.is_file() else None), (error if error.is_file() else None)
        if report is None and error is None:
            continue
        stub = report is None or has_stub_marker(report)
        model = cached_lane_model(directory, name) or models.get(name)
        reviewers.append(Reviewer(name, instances.get(name, {}).get("cli"),
                                  model if isinstance(model, str) else None,
                                  "failed" if stub else "done", report, error))
    return reviewers


def past_runs(root: Path, phase: str) -> list[ReviewRun]:
    folder = phase_dir(root, phase)
    if folder is None:
        return []
    try:
        entries = [(PAST_NAME.fullmatch(e.name), e) for e in (folder / ".review-diagnostics").iterdir()
                   if stamp_time(e.name) is not None and e.is_dir()]
    except OSError:
        return []
    stamps = {e: stamp_time(e.name) for _, e in entries}
    attached, owner = reviews_md_of(folder), None
    if attached is not None and stamps:
        near = min(stamps.items(), key=lambda item: (abs(item[1] - attached[2]), -item[1].timestamp()))
        if abs(near[1] - attached[2]) <= ATTACH_WINDOW:
            owner = near[0]
    review = read_review_config(root)
    runs = []
    for match, entry in entries:
        mine = attached if entry == owner else None
        models = mine[1].get("models") if mine else None
        try:
            reviewers = past_reviewers(entry, review, models if isinstance(models, dict) else {})
        except OSError:
            continue
        runs.append(ReviewRun(match.group(2), "past", folder.name.split("-")[0], stamps[entry],
                              entry, reviewers, mine[0] if mine else None))
    return sorted(runs, key=lambda r: r.started, reverse=True)


def phase_names(root: Path) -> list[str]:
    try:
        return sorted(d.name.split("-")[0] for d in (root / ".planning" / "phases").iterdir()
                      if d.is_dir())
    except OSError:
        return []


def past_run_for(root: Path, key: str, phase: str | None) -> ReviewRun | None:
    for name in [phase] if phase else phase_names(root):
        for run in past_runs(root, name):
            if run.key == key:
                return run
    return None


def attach_reviews_md(run: ReviewRun, root: Path) -> None:
    """A live run gets the phase's REVIEWS.md once it was written after the run began."""
    folder = phase_dir(root, run.phase) if run.phase else None
    found = reviews_md_of(folder) if folder else None
    if found is not None and found[2] > run.started:
        run.reviews_md = found[0]


def newest_stamp_phase(root: Path) -> str | None:
    best = None
    for name in phase_names(root):
        folder = phase_dir(root, name)
        if folder is None:
            continue
        try:
            stamps = [e.name[:16] for e in (folder / ".review-diagnostics").iterdir()
                      if stamp_time(e.name) is not None]
        except OSError:
            continue
        if stamps and (best is None or max(stamps) > best[0]):
            best = (max(stamps), name)
    return best[1] if best else None


def scan(root: Path, phase: str | None = None, now: datetime | None = None) -> Listing:
    defaulted = phase is None
    phase = phase or current_phase(root)
    phase = normalise_phase(phase) if phase else None
    past = past_runs(root, phase) if phase else []
    fell_back = False
    if not past and defaulted:
        other = newest_stamp_phase(root)
        if other is not None:
            phase, past, fell_back = other, past_runs(root, other), True
    keys = {r.key for r in past}
    live, stale = [], []
    for run in scan_live(root, now):
        attach_reviews_md(run, root)
        if run.kind == "live":
            live.append(run)
        elif run.key not in keys:
            stale.append(run)
    return Listing(phase, fell_back, live, stale, past)


def refresh(run: ReviewRun, root: Path, now: datetime | None = None) -> ReviewRun:
    """Re-evaluate one run. A vanished temp directory hands over to its diagnostics copy;
    without one (or when the run no longer belongs here) it stays "stale"."""
    if run.kind == "past":
        return run
    now = now or datetime.now(timezone.utc)
    try:
        started, _, until = run_window(run.directory)
        pool = fetch_candidates([(started - START_MARGIN, until)], {run_digest(run.directory)})
        again = read_run(run.directory, root, read_review_config(root), pool, now, git_root(root))
    except OSError:
        again = None
    if again is not None:
        attach_reviews_md(again, root)
        return again
    if not run.directory.exists():
        past = past_run_for(root, run.key, run.phase)
        if past is not None:
            old = {r.name: r for r in run.reviewers}
            for reviewer in past.reviewers:
                before = old.get(reviewer.name)
                if before is not None:
                    reviewer.model = reviewer.model or before.model
                    reviewer.cli = reviewer.cli or before.cli
                    if before.candidate is not None:  # matched by prompt digest: certain
                        reviewer.candidate, reviewer.log_verified = before.candidate, True
            return past
    run.kind = "stale"
    return run


PAST_LOG_LOOKBACK = timedelta(hours=2)


def previous_stamp(run: ReviewRun) -> datetime | None:
    """The stamp of the newest past run of the same phase that is older than `run`."""
    try:
        stamps = [stamp_time(e.name) for e in run.directory.parent.iterdir()]
    except OSError:
        return None
    older = [s for s in stamps if s is not None and s < run.started]
    return max(older) if older else None


def stream_text(stream: ClaudeStream | OpencodeStream) -> str:
    """The assistant text blocks a stream has read so far."""
    return "\n\n".join(block.text for block in stream.blocks if block.kind == "text")


def squeezed(text: str) -> str:
    return "".join(text.split())


def session_text(candidate: Candidate) -> str:
    """A session's assistant text with all whitespace removed, for the report check."""
    if candidate.cli == "opencode":
        stream = OpencodeStream(candidate.source, candidate.session_id)
        try:
            stream.poll()
        finally:
            stream.close()
    else:
        stream = ClaudeStream(candidate.source)
        stream.poll()
    return squeezed(stream_text(stream))


def own_candidates(reviewer: Reviewer, candidates: list[Candidate]) -> list[Candidate]:
    """Sessions of the reviewer's CLI and model (CLI only when the model is unknown), oldest first."""
    return sorted((c for c in candidates if c.cli == reviewer.cli
                   and (reviewer.model is None or same_model(reviewer.model, c.model))),
                  key=lambda c: c.start)


def checkable_report(reviewer: Reviewer) -> str | None:
    """The report without whitespace, or None when there is none or it is a GSD stub,
    whose text never appears in a session."""
    if reviewer.report is None:
        return None
    try:
        if has_stub_marker(reviewer.report):
            return None
        report = squeezed(reviewer.report.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    return report or None


def assign_logs(reviewers: list[Reviewer], candidates: list[Candidate]) -> None:
    """Give each reviewer at most one session; no session goes to two reviewers. First,
    sessions whose text contains a reviewer's report (newest first) are verified matches.
    Then, from what remains, a reviewer of known model with exactly one session of its
    own gets it as verified; otherwise the newest remaining one, unverified. Reviewers of
    unknown model pick last."""
    texts: dict[tuple[str, str], str] = {}

    def text(candidate: Candidate) -> str:
        key = (candidate.cli, candidate.session_id)
        if key not in texts:
            texts[key] = session_text(candidate)
        return texts[key]

    claimed: set[tuple[str, str]] = set()
    pools = {r.name: own_candidates(r, candidates) for r in reviewers}
    for reviewer in reviewers:
        report = checkable_report(reviewer)
        if report is None:
            continue
        for candidate in reversed(pools[reviewer.name]):
            if (candidate.cli, candidate.session_id) not in claimed and report in text(candidate):
                reviewer.candidate, reviewer.log_verified = candidate, True
                claimed.add((candidate.cli, candidate.session_id))
                break
    for reviewer in sorted(reviewers, key=lambda r: r.model is None):
        if reviewer.candidate is not None:
            continue
        free = [c for c in pools[reviewer.name] if (c.cli, c.session_id) not in claimed]
        if free:
            reviewer.candidate = free[-1]
            reviewer.log_verified = reviewer.model is not None and len(pools[reviewer.name]) == 1
            claimed.add((free[-1].cli, free[-1].session_id))


def match_past_logs(root: Path, run: ReviewRun, previous: datetime | None) -> ReviewRun:
    """A copy of a past run whose reviewers carry their session logs, matched by CLI and
    model between the previous past run's stamp (or PAST_LOG_LOOKBACK before) and this
    run's stamp. Reviewers that already know their session keep it."""
    since, until = previous or run.started - PAST_LOG_LOOKBACK, run.started
    reviewers = [replace(r) for r in run.reviewers]
    open_ = [r for r in reviewers if r.candidate is None and r.cli in ("claude", "opencode")]
    if open_:
        top = git_root(root)
        candidates = claude_candidates(top, since, until) + opencode_candidates(top, since, None, until)
        known = {(r.candidate.cli, r.candidate.session_id) for r in reviewers if r.candidate}
        assign_logs(open_, [c for c in candidates if (c.cli, c.session_id) not in known])
    return replace(run, reviewers=reviewers)
