"""Read-only terminal viewer for live and past GSD cross-AI review runs."""

from __future__ import annotations

import asyncio
import functools
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import ScrollableContainer
from textual.screen import Screen
from textual.widgets import Footer, ListItem, ListView, Markdown, Static, Tab, Tabs

from . import reviews
from .review_streams import Block, ClaudeStream, OpencodeStream

CODEX_COPY = "Codex reviews run without a session log; the report appears here when the reviewer finishes."
EMPTY = "No review runs found for this project."
REVIEWS_TAB = "REVIEWS.md"
GLYPHS = {"waiting": "·", "running": "▸", "stalled": "‖", "done": "✓", "failed": "✗"}
KIND_LABELS = {"live": "live", "stale": "not cleaned up", "past": "past"}
MODEL_SUFFIX = re.compile(r"\s*\([^()]*\)\s*$")
REFRESH_FAILED = " · refresh failed, retrying"
NO_LOG = "No session log found for {name}. Claude Code keeps session logs for 30 days; Codex reviews have none."
UNVERIFIED = "Log matched by time and model; not verified against the report."


def short_model(value: str | None) -> str:
    """`openrouter/x-ai/grok-4.7 (reasoning=high)` -> `grok-4.7`."""
    if not value:
        return ""
    return MODEL_SUFFIX.sub("", value).rsplit("/", 1)[-1]


def short_name(name: str) -> str:
    return name.removesuffix("-review") or name


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def stream_markdown(blocks: list[Block], show_reasoning: bool) -> str:
    """Text blocks as written; reasoning and tool blocks as (dimmed) quotes when shown."""
    parts = []
    for block in blocks:
        if block.kind == "text":
            if block.text.strip():
                parts.append(block.text)
        elif show_reasoning and block.kind == "reasoning":
            if block.text.strip():
                parts.append("\n".join(f"> {line}" for line in block.text.splitlines()))
        elif show_reasoning and block.kind == "tool":
            parts.append("> `" + " ".join(block.text.replace("`", "'").split()) + "`")
    return "\n\n".join(parts)


def run_row(run: reviews.ReviewRun) -> str:
    when = f"{run.started.astimezone():%Y-%m-%d %H:%M}"
    states = "  ".join(f"{short_name(r.name)} {GLYPHS.get(r.state, '?')}" for r in run.reviewers)
    extra = "  · REVIEWS.md" if run.reviews_md else ""
    return f"{run.phase or '?'}  started {when}  {states or 'no reviewers'}{extra}  · {run.key}"


class RunRow(ListItem):
    def __init__(self, run: reviews.ReviewRun, label: str) -> None:
        self.run = run
        super().__init__(Static(Text(label)))


class PickerScreen(Screen):
    """Live, not-cleaned-up and past runs; refreshed every interval."""

    AUTO_FOCUS = "#run-list"

    def __init__(self) -> None:
        super().__init__()
        self.title_text = self.base_title = "gsd-cli / Reviews"
        self.lines: list[str] = []
        self.runs: list[reviews.ReviewRun] = []
        self.loaded = False
        self._signature: tuple | None = None
        self._busy = False

    def compose(self) -> ComposeResult:
        yield Static(self.title_text, id="picker-title", classes="screen-title", markup=False)
        yield ListView(id="run-list")
        yield Static(EMPTY, id="empty-picker")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#empty-picker").display = False
        self.set_interval(self.app.interval, self.tick)
        self.tick()

    def on_screen_resume(self) -> None:
        self.tick()

    def tick(self) -> None:
        if not self._busy and self.app.screen is self:
            self._busy = True
            self.run_worker(self.reload(), group="picker")

    async def reload(self) -> None:
        try:
            listing, current = await self.app.blocking(self.load)
        except Exception:  # e.g. an unforeseen log shape: keep the last view, retry next tick
            self.set_title(self.base_title + REFRESH_FAILED)
            return
        else:
            await self.show(listing, current)
        finally:
            self._busy = False

    def set_title(self, title: str) -> None:
        if title != self.title_text:
            self.title_text = title
            self.query_one("#picker-title", Static).update(title)

    def load(self) -> tuple[reviews.Listing, str | None]:
        root = self.app.root
        current = reviews.current_phase(root)
        return reviews.scan(root, self.app.phase), reviews.normalise_phase(current) if current else None

    async def show(self, listing: reviews.Listing, current: str | None) -> None:
        title = "gsd-cli / Reviews" + (f" · phase {listing.phase}" if listing.phase else "")
        if listing.fell_back:
            title += f" (no reviews for phase {current or 'unknown'}; showing {listing.phase})"
        groups = [("Live", listing.live), ("Not cleaned up", listing.stale),
                  (f"Past runs · {listing.phase}" if listing.phase else "Past runs", listing.past)]
        rows: list[tuple[str, reviews.ReviewRun | None]] = []
        for heading, runs in groups:
            if runs:
                rows.append((heading, None))
                rows.extend((run_row(run), run) for run in runs)
        signature = (title, tuple(label for label, _ in rows))
        self.loaded = True
        self.base_title = title
        self.set_title(title)
        if signature == self._signature:
            return
        self._signature = signature
        view = self.query_one("#run-list", ListView)
        selected = getattr(view.highlighted_child, "run", None)
        selected_key = selected.key if selected else None
        self.runs = [run for _, run in rows if run is not None]
        self.lines = [label for label, _ in rows] or [EMPTY]
        self.query_one("#empty-picker").display = not rows
        view.display = bool(rows)
        await view.clear()
        items = [RunRow(run, label) if run else ListItem(Static(Text(label)), disabled=True,
                                                         classes="picker-group")
                 for label, run in rows]
        await view.extend(items)
        index = next((i for i, (_, run) in enumerate(rows) if run and run.key == selected_key),
                     next((i for i, (_, run) in enumerate(rows) if run), None))
        view.index = index

    @on(ListView.Selected, "#run-list")
    def open_run(self, event: ListView.Selected) -> None:
        if isinstance(event.item, RunRow):
            self.app.push_screen(ReaderScreen(event.item.run))


class ReaderBody(ScrollableContainer):
    """Scrolling up by hand turns follow mode off."""

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.screen.follow = False

    def action_scroll_up(self) -> None:
        self.screen.follow = False
        super().action_scroll_up()

    def action_page_up(self) -> None:
        self.screen.follow = False
        super().action_page_up()

    def action_scroll_home(self) -> None:
        self.screen.follow = False
        super().action_scroll_home()


class ReaderScreen(Screen):
    """One tab per reviewer (plus REVIEWS.md); live runs follow their reviewers' streams."""

    AUTO_FOCUS = "#reader-body"
    BINDINGS = [
        Binding("escape", "back", "Reviews"),
        Binding("left", "tab(-1)", "Tab", key_display="←/→", priority=True),
        Binding("right", "tab(1)", "Tab", show=False, priority=True),
        Binding("r", "reasoning", "Reasoning/tools"),
        Binding("l", "log", "Log/report"),
        Binding("f", "follow", "Follow"),
    ]

    def __init__(self, run: reviews.ReviewRun) -> None:
        super().__init__()
        self.run = run
        self.selected: str | None = None
        self.show_reasoning = False
        self.log_tabs: set[str] = set()  # tabs showing the session log instead of the report
        self.follow = True
        self.log_from_top = False  # a log was just opened: show it from its start
        self.loaded = False
        self.markdown_source = ""
        self.title_text = self.heading(run)
        self.streams: dict[tuple[str, str], tuple[str, ClaudeStream | OpencodeStream]] = {}
        self._tab_names: dict[str, str] = {}
        self._tab_generation = 0
        self._busy = False
        self._pending = False
        self._pending_refresh = False
        self._closed = False
        self._matched: dict[str, reviews.ReviewRun] = {}  # past runs with matched logs (worker thread)

    @staticmethod
    def heading(run: reviews.ReviewRun) -> str:
        return f"gsd-cli / {run.phase or 'unknown phase'} / {KIND_LABELS.get(run.kind, run.kind)}"

    def set_title(self, title: str) -> None:
        if title != self.title_text:
            self.title_text = title
            self.query_one("#reader-title", Static).update(title)

    def compose(self) -> ComposeResult:
        yield Static(self.title_text, id="reader-title", classes="screen-title", markup=False)
        yield Tabs(id="reviewer-tabs")
        with ReaderBody(id="reader-body"):
            yield Markdown(id="document", open_links=False)
        yield Footer()

    async def on_mount(self) -> None:
        await self.sync_tabs()
        self.set_interval(self.app.interval, self.tick)
        self.schedule(refresh=False)

    def on_unmount(self) -> None:
        self._closed = True
        self.app.submit(self.close_streams)

    def close_streams(self) -> None:
        """Runs on the worker thread, after any poll queued before it."""
        for _, stream in self.streams.values():
            if isinstance(stream, OpencodeStream):
                stream.close()
        self.streams.clear()

    # Tabs

    def tab_entries(self) -> list[tuple[str, str]]:
        entries = []
        for reviewer in self.run.reviewers:
            model = short_model(reviewer.model)
            label = f"{reviewer.name} · {model}" if model else reviewer.name
            entries.append((reviewer.name, f"{label} {GLYPHS.get(reviewer.state, '?')} {reviewer.state}"))
        if self.run.reviews_md is not None:
            entries.append((REVIEWS_TAB, REVIEWS_TAB))
        return entries

    def tab_labels(self) -> list[str]:
        return [str(tab.label) for tab in self.query(Tab)]

    async def sync_tabs(self) -> None:
        tabs = self.query_one("#reviewer-tabs", Tabs)
        entries = self.tab_entries()
        names = [name for name, _ in entries]
        if self.selected not in names:
            self.selected = names[0] if names else None
        if names == list(self._tab_names.values()):
            for tab_id, (_, label) in zip(self._tab_names, entries):
                tab = tabs.query_one(f"#{tab_id}", Tab)
                if str(tab.label) != label:
                    tab.label = label
            return
        self._tab_generation += 1
        self._tab_names = {f"tab-{self._tab_generation}-{i}": name for i, name in enumerate(names)}
        await tabs.clear()
        for (tab_id, _), (_, label) in zip(self._tab_names.items(), entries):
            await tabs.add_tab(Tab(label, id=tab_id))
        for tab_id, name in self._tab_names.items():
            if name == self.selected:
                tabs.active = tab_id

    @on(Tabs.TabActivated, "#reviewer-tabs")
    def select_tab(self, event: Tabs.TabActivated) -> None:
        if event.tab is None or event.tab.id != event.tabs.active:
            return  # superseded by a later activation, e.g. while tabs are rebuilt
        name = self._tab_names.get(event.tab.id)
        if name is not None and name != self.selected:
            self.selected = name
            self.follow = name not in self.log_tabs
            self.log_from_top = name in self.log_tabs
            self.schedule(refresh=False)

    # Polling

    def tick(self) -> None:
        if self.run.kind != "past" and self.app.screen is self:
            self.schedule(refresh=True)

    def schedule(self, *, refresh: bool) -> None:
        """Queue a load; loads of this view never overlap."""
        self._pending = True
        self._pending_refresh |= refresh
        if not self._busy and not self._closed:
            self._busy = True
            self.run_worker(self.drain(), group="reader")

    async def drain(self) -> None:
        try:
            while self._pending and not self._closed:
                refresh, self._pending, self._pending_refresh = self._pending_refresh, False, False
                selected, reasoning = self.selected, self.show_reasoning
                log = selected in self.log_tabs
                try:
                    run, source = await self.app.blocking(self.load, self.run, selected, reasoning, log,
                                                          refresh)
                except Exception:  # keep the last view; the next tick retries
                    if not self._closed:
                        self.set_title(self.heading(self.run) + REFRESH_FAILED)
                    return
                if self._closed:
                    return
                await self.apply(run, selected, reasoning, log, source)
        finally:
            self._busy = False

    def load(self, run: reviews.ReviewRun, selected: str | None, reasoning: bool, log: bool,
             refresh: bool) -> tuple[reviews.ReviewRun, str]:
        """Runs on the worker thread: refresh the run, match a past run's session logs
        once, then read the selected tab."""
        if refresh:
            run = reviews.refresh(run, self.app.root)
        if run.kind == "past":
            run = self.matched(run, selected, log)
        return run, self.source(run, selected, reasoning, log)

    def matched(self, run: reviews.ReviewRun, selected: str | None, log: bool) -> reviews.ReviewRun:
        """The past run with its session logs, matched once per run key. Matched again when
        a log is asked for an opencode reviewer that found none: an opencode lookup error
        looks like an empty result. A matching error only surfaces in the log view; the
        report view falls back to the unmatched run and the next load retries."""
        known = self._matched.get(run.key)
        if known is not None and log:
            reviewer = next((r for r in known.reviewers if r.name == selected), None)
            if reviewer is not None and reviewer.cli == "opencode" and reviewer.candidate is None:
                known = None
        if known is None:
            try:
                known = reviews.match_past_logs(self.app.root, run, reviews.previous_stamp(run))
            except Exception:
                if log:
                    raise
                return run
            self._matched[run.key] = known
        return known

    def source(self, run: reviews.ReviewRun, selected: str | None, reasoning: bool,
               log: bool = False) -> str:
        if selected == REVIEWS_TAB:
            text = read_text(run.reviews_md) if run.reviews_md else None
            return text if text is not None else "REVIEWS.md is unavailable."
        reviewer = next((r for r in run.reviewers if r.name == selected), None)
        if reviewer is None:
            return "This run has no reviewers yet."
        if self.finished(run, reviewer) and log:
            return self.log_source(run, reviewer, reasoning)
        if self.finished(run, reviewer):
            report = read_text(reviewer.report) if reviewer.report else None
            if report is not None:
                return report
            error = read_text(reviewer.error) if reviewer.error else None
            if error is not None:
                return f"{reviewer.name} wrote no report. Its error output:\n\n```text\n{error.rstrip()}\n```"
            return f"{reviewer.name} finished without a report."
        if reviewer.cli == "codex":
            return CODEX_COPY
        if reviewer.candidate is None:
            if reviewer.state == "waiting":
                return f"Waiting for {reviewer.name} to start."
            return f"{reviewer.name} has started; its session log has not been found yet."
        stream = self.stream_for(run, reviewer)
        stream.poll()
        return stream_markdown(stream.blocks, reasoning) or f"{reviewer.name} has started; no text yet."

    @staticmethod
    def finished(run: reviews.ReviewRun, reviewer: reviews.Reviewer) -> bool:
        return run.kind == "past" or reviewer.state in ("done", "failed")

    def log_source(self, run: reviews.ReviewRun, reviewer: reviews.Reviewer, reasoning: bool) -> str:
        if reviewer.candidate is None:
            return NO_LOG.format(name=reviewer.name)
        stream = self.stream_for(run, reviewer)
        stream.poll()
        text = stream_markdown(stream.blocks, reasoning) or f"The session log of {reviewer.name} has no text."
        return f"{UNVERIFIED}\n\n{text}" if reviewer.log_verified is False else text

    def stream_for(self, run: reviews.ReviewRun, reviewer: reviews.Reviewer):
        candidate = reviewer.candidate
        key = (run.key, reviewer.name)
        known = self.streams.get(key)
        if known is not None and known[0] == candidate.session_id:
            return known[1]
        if known is not None and isinstance(known[1], OpencodeStream):
            known[1].close()
        if candidate.cli == "opencode":
            stream = OpencodeStream(candidate.source, candidate.session_id)
        else:
            stream = ClaudeStream(candidate.source)
        self.streams[key] = (candidate.session_id, stream)
        return stream

    async def apply(self, run: reviews.ReviewRun, selected: str | None, reasoning: bool, log: bool,
                    source: str) -> None:
        self.run = run
        self.set_title(self.heading(run))
        await self.sync_tabs()
        if selected != self.selected or reasoning != self.show_reasoning or log != (selected in self.log_tabs):
            self.schedule(refresh=False)  # the view changed while loading; read it again
            return
        streaming = log or (source != CODEX_COPY and self.run.kind != "past" and selected != REVIEWS_TAB)
        markdown = self.query_one("#document", Markdown)
        markdown.set_class(streaming, "stream")
        if source != self.markdown_source or not self.loaded:
            self.markdown_source = source
            await markdown.update(source)
            if log and self.log_from_top:
                self.log_from_top = False
                self.call_after_refresh(self.scroll_to_top)
            elif self.follow:
                self.call_after_refresh(self.scroll_to_end)
        self.loaded = True

    def scroll_to_top(self) -> None:
        self.query_one("#reader-body", ReaderBody).scroll_home(animate=False, immediate=True)

    def scroll_to_end(self) -> None:
        if self.follow:
            self.query_one("#reader-body", ReaderBody).scroll_end(animate=False, immediate=True)

    # Actions

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_tab(self, direction: int) -> None:
        tabs = self.query_one("#reviewer-tabs", Tabs)
        if direction > 0:
            tabs.action_next_tab()
        else:
            tabs.action_previous_tab()

    def action_reasoning(self) -> None:
        self.show_reasoning = not self.show_reasoning
        self.schedule(refresh=False)

    def action_log(self) -> None:
        """Switch a finished reviewer's tab between its report and its session log."""
        reviewer = next((r for r in self.run.reviewers if r.name == self.selected), None)
        if reviewer is None or not self.finished(self.run, reviewer):
            return
        self.log_tabs ^= {reviewer.name}
        opened = reviewer.name in self.log_tabs
        # A log's text alone is mostly the report: open it from the top with reasoning and
        # tool calls shown, which hold the reviewer's work.
        self.show_reasoning = self.show_reasoning or opened
        self.follow = not opened
        self.log_from_top = opened
        self.schedule(refresh=False)

    def action_follow(self) -> None:
        self.follow = True
        self.scroll_to_end()


class ReviewApp(App[None]):
    """Picker of review runs and a reader per run; never writes anything."""

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
    ]

    CSS = """
    Screen { background: $surface; }
    .screen-title {
        background: $panel; color: $text; text-style: bold;
        padding: 0 1; height: 1; width: 1fr; text-wrap: nowrap; text-overflow: ellipsis;
    }
    #run-list { height: 1fr; }
    #run-list ListItem { padding: 0 1; }
    #run-list ListItem Static { text-wrap: nowrap; text-overflow: ellipsis; }
    #run-list .picker-group { color: $primary; text-style: bold; opacity: 1; }
    #empty-picker { height: 1fr; padding: 1 2; }
    #reviewer-tabs { height: 2; }
    #reader-body { height: 1fr; scrollbar-size: 1 1; }
    #document { padding: 0 1; }
    #document.stream MarkdownBlockQuote { color: $text-muted; text-style: italic; }
    """

    def __init__(self, root: Path, phase: str | None, *, interval: float = 1.0) -> None:
        super().__init__()
        self.root = root
        self.phase = phase
        self.interval = interval
        # One thread for every file and database read: the event loop stays responsive,
        # reads never overlap, and each opencode connection stays on the thread that opened it.
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gsd-cli-tui")

    def submit(self, function, *args) -> None:
        try:
            self.executor.submit(function, *args)
        except RuntimeError:
            pass  # already shut down

    async def blocking(self, function, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, functools.partial(function, *args))

    def on_mount(self) -> None:
        self.push_screen(PickerScreen())

    def on_unmount(self) -> None:
        self.executor.shutdown(wait=True)


def run_tui(root: Path, phase: str | None) -> None:
    ReviewApp(root, phase).run()
