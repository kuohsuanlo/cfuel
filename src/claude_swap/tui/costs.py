"""The costs screen: repos on the left, what the highlighted one spent on the right.

NOT A BILL. A subscription is flat; this is what the same work would have cost
at the API's list price on the day it was done.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, OptionList, Static

from claude_swap import usage_ledger
from claude_swap.brief import NARROW_BELOW
from claude_swap.pricing import model_label
from claude_swap.tui.theme import Palette

#: How often the log is brought up to date while a screen is open.
SWEEP_EVERY_S = 120.0

PERIODS = ("all time", "today", "last 7 days", "this month", "last month")
_BAR_W = 16
_MAX_LEAVES = 10


class CostFeed:
    """The usage log, kept current without ever blocking the screen.

    The sweep is its own process: the first one reads tens of GB, and in a
    thread it would hold the interpreter the animation runs on.
    """

    enabled = True

    def __init__(self) -> None:
        self.root: Path | None = None
        self.rows: list[dict] = []
        #: Changes whenever ``rows`` does.
        self.version = 0
        #: Share read by a sweep long enough to be worth showing, else None.
        self.progress: float | None = None
        self._stamp = 0.0
        self._thread: threading.Thread | None = None

    def open(self, root: Path) -> None:
        if root != self.root:
            self.root, self.rows, self._stamp = root, [], 0.0
            self.version += 1

    def poll(self) -> None:
        """Start a refresh if one is due. Returns at once."""
        if not self.enabled or self.root is None:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        if time.monotonic() - self._stamp < SWEEP_EVERY_S and self._stamp:
            return
        self._thread = threading.Thread(
            target=self._refresh, args=(self.root,), daemon=True
        )
        self._thread.start()

    def _refresh(self, root: Path) -> None:
        if not self.rows:
            self._publish(root)  # what is on disk already, before the wait
        started = published = time.monotonic()
        try:
            sweep = subprocess.Popen(
                [sys.executable, "-m", "claude_swap.usage_ledger", str(root)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, text=True,
            )
            for line in sweep.stdout or ():
                now = time.monotonic()
                try:
                    self.progress = float(line) if now - started > 3 else None
                except ValueError:
                    continue
                if now - published > 30:
                    self._publish(root)
                    published = time.monotonic()
            sweep.wait()
        except OSError:
            pass
        self.progress = None
        self._publish(root)
        self._stamp = time.monotonic()

    def _publish(self, root: Path) -> None:
        rows = usage_ledger.load_rows(root)
        if root == self.root:
            self.rows = rows
            self.version += 1


feed = CostFeed()


def in_period(rows: list[dict], period: str, today: date | None = None) -> list[dict]:
    today = today or date.today()
    month = today.replace(day=1)
    if period == "today":
        first, last = today, today
    elif period == "last 7 days":
        first, last = today - timedelta(days=6), today
    elif period == "this month":
        first, last = month, today
    elif period == "last month":
        last = month - timedelta(days=1)
        first = last.replace(day=1)
    else:
        return rows
    low, high = first.isoformat(), last.isoformat()
    return [row for row in rows if low <= row["day"] <= high]


def short_repo(repo: str) -> str:
    """``owner/name`` -> ``name``; a repo with no GitHub keeps its remark."""
    return repo if repo.startswith("(") else repo.rsplit("/", 1)[-1]


def dollars(usd: float) -> str:
    return f"${usd:,.0f}" if usd >= 10 or usd == 0 else f"${usd:,.2f}"


def _tokens(count: float) -> str:
    for size, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if count >= size:
            return f"{count / size:.1f}{unit}"
    return f"{count:.0f}"


def detail_text(rows: list[dict], repo: str | None, width: int, colours: Palette) -> Text:
    """One repo's spend as a folder tree: models, months, sessions, who ran it."""
    whole = sum(row["usd"] for row in rows)
    rows = [row for row in rows if repo is None or row["repo"] == repo]
    usd = sum(row["usd"] for row in rows)
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(repo or "all repos", style=f"bold {colours.foreground}")
    text.append(f"   {dollars(usd)}", style=f"bold {colours.sev_ok}")
    if repo is not None and whole:
        text.append(f"   {usd / whole:.1%} of everything", style=colours.muted)
    text.append(
        f"\n{sum(row['requests'] for row in rows):,} requests"
        f" · {_tokens(sum(row['tokens'] for row in rows))} tokens\n",
        style=colours.track,
    )
    if not rows:
        return text
    agent = {True: "subagents", False: "main chats"}
    branches: list[tuple[str, list[tuple[str, float]]]] = [
        ("models", [(model_label(name), cost) for name, cost, *_ in
                    usage_ledger.ranked(rows, "model")]),
        ("months", sorted(((name, cost) for name, cost, *_ in
                           usage_ledger.ranked(rows, "month")), reverse=True)),
        ("sessions", [(name, cost) for name, cost, *_ in
                      usage_ledger.ranked(rows, "session")]),
        ("run by", [(agent[name], cost) for name, cost, *_ in
                    usage_ledger.ranked(rows, "agent")]),
    ]
    bar = _BAR_W if width >= 56 else 0
    name_w = max(10, min(30, width - 7 - 9 - 6 - (bar + 2 if bar else 0)))
    for index, (branch, leaves) in enumerate(branches):
        last = index == len(branches) - 1
        text.append("\n" + ("└─ " if last else "├─ "), style=colours.track)
        text.append(f"{branch}/", style=f"bold {colours.accent}")
        rest = leaves[_MAX_LEAVES:]
        leaves = leaves[:_MAX_LEAVES]
        if rest:
            leaves.append((f"+{len(rest)} more", sum(cost for _, cost in rest)))
        for position, (name, cost) in enumerate(leaves):
            share = cost / usd if usd else 0.0
            text.append("\n" + ("   " if last else "│  "), style=colours.track)
            text.append(
                "└─ " if position == len(leaves) - 1 else "├─ ", style=colours.track
            )
            label = Text(name, style=colours.foreground)
            label.truncate(name_w, overflow="ellipsis", pad=True)
            text.append_text(label)
            if bar:
                full = round(share * bar)
                text.append("  " + "█" * full, style=colours.accent)
                text.append("·" * (bar - full), style=colours.track)
            text.append(f"{dollars(cost):>9}", style=colours.sev_ok)
            text.append(f"{share:>6.0%}", style=colours.muted)
    return text


class CostsScreen(Screen):
    BINDINGS = [
        Binding("escape,c,q", "app.pop_screen", "Back"),
        Binding("left", "period(-1)", "Period"),
        Binding("right", "period(1)", "Period", show=False),
        Binding("space", "more", "Scroll"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._period = 0
        self._repos: list[str | None] = []
        self._drawn: tuple | None = None

    def compose(self) -> ComposeResult:
        yield Static("", id="costs-title")
        with Horizontal(id="costs-body"):
            yield OptionList(id="costs-repos")
            with VerticalScroll(id="costs-detail", can_focus=False):
                yield Static("", id="costs-tree")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()
        self._refresh_all()
        self.set_interval(1.0, self._refresh_all)

    def on_resize(self) -> None:
        self.set_class(self.size.width < NARROW_BELOW, "narrow")
        self._drawn = None
        self.call_after_refresh(self._refresh_all)

    def action_period(self, step: int) -> None:
        self._period = (self._period + step) % len(PERIODS)
        self._refresh_all()

    def action_more(self) -> None:
        """Page through the tree; from the end, back to the top."""
        pane = self.query_one("#costs-detail")
        if pane.scroll_y >= pane.max_scroll_y:
            pane.scroll_home(animate=False)
        else:
            pane.scroll_page_down(animate=False)

    def _rows(self) -> list[dict]:
        return in_period(feed.rows, PERIODS[self._period])

    def _refresh_all(self) -> None:
        feed.poll()
        colours = Palette.from_theme(self.app.current_theme)
        rows = self._rows()
        title = Text(no_wrap=True, overflow="ellipsis")
        title.append("Costs  ", style=f"bold {colours.foreground}")
        title.append(
            dollars(sum(row["usd"] for row in rows)), style=f"bold {colours.sev_ok}"
        )
        title.append(f"  ← {PERIODS[self._period]} →", style=colours.accent)
        if feed.progress is not None:
            title.append(f"  counting {feed.progress:.0%}", style=colours.sev_warn)
        title.append("  API list price of the day, not a bill", style=colours.track)
        self.query_one("#costs-title", Static).update(title)
        drawn = (feed.version, self._period, self.app.theme)
        if drawn != self._drawn:
            self._drawn = drawn
            self._fill_list(rows, colours)
        self._show_detail()

    def _fill_list(self, rows: list[dict], colours: Palette) -> None:
        """Rebuild the list with the same repo still highlighted."""
        listing = self.query_one(OptionList)
        chosen = self._chosen()
        ranking = usage_ledger.ranked(rows, "repo")
        if chosen is not None and all(repo != chosen for repo, *_ in ranking):
            ranking.append((chosen, 0.0, 0, 0))  # idle this period, still picked
        whole = sum(usd for _, usd, *_ in ranking)
        width = max(24, listing.content_size.width or 40)
        prompts = []
        for name, usd in [("all repos", whole)] + [
            (short_repo(repo), usd) for repo, usd, *_ in ranking
        ]:
            line = Text(no_wrap=True)
            label = Text(name, style=colours.foreground)
            label.truncate(max(8, width - 17), overflow="ellipsis", pad=True)
            line.append_text(label)
            line.append(f"{dollars(usd):>10}", style=colours.sev_ok)
            line.append(f"{usd / whole if whole else 0:>5.0%}", style=colours.muted)
            prompts.append(line)
        self._repos = [None, *(repo for repo, *_ in ranking)]
        listing.clear_options()
        listing.add_options(prompts)
        listing.highlighted = (
            self._repos.index(chosen) if chosen in self._repos else 0
        )

    def _chosen(self) -> str | None:
        index = self.query_one(OptionList).highlighted
        if index is None or index >= len(self._repos):
            return None
        return self._repos[index]

    def on_option_list_option_highlighted(self, _event) -> None:
        self.query_one("#costs-detail").scroll_home(animate=False)
        self._show_detail()

    def _show_detail(self) -> None:
        pane = self.query_one("#costs-detail")
        self.query_one("#costs-tree", Static).update(detail_text(
            self._rows(), self._chosen(), pane.content_size.width or 60,
            Palette.from_theme(self.app.current_theme),
        ))
