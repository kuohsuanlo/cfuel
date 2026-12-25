"""The costs screen: repos or sessions on the left, the highlighted one on the right.

NOT A BILL. A subscription is flat; this is what the same work would have cost
at the API's list price on the day it was done.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Input, OptionList, Static

from claude_swap import usage_ledger
from claude_swap.brief import NARROW_BELOW
from claude_swap.paths import get_claude_config_home
from claude_swap.pricing import PRICES, model_label, successor
from claude_swap.tui.modals import ConfirmModal
from claude_swap.tui.theme import Palette

#: How often the log is brought up to date while a screen is open.
SWEEP_EVERY_S = 120.0

PERIODS = (
    "all time", "today", "last 7 days", "last 30 days", "this month", "last month",
)
SORTS = ("cost", "A-Z", "last used")
#: What the left side can list; the names are fields of a row.
LISTS = ("repo", "session")
_BAR_W = 16
_MAX_LEAVES = 10
#: One hue per model, in a fixed order whose neighbours stay apart for
#: colour-blind readers too; ``(dark theme, light theme)``.
_HUES = (
    ("#338ced", "#257de0"), ("#e76624", "#f47230"), ("#00a888", "#00b894"),
    ("#d28e05", "#f2a600"), ("#e24d8b", "#ee7fac"), ("#0aac23", "#008a17"),
    ("#9887ef", "#6a4ce2"), ("#eb6263", "#ec4647"),
)
_OTHER = "other"
#: Old logs worth interrupting for, once.
_OFFER_BYTES = 1_000_000_000
_AXIS_W = 8


class CostFeed:
    """The usage log, kept current without ever blocking the screen.

    The sweep is its own process: the first one reads tens of GB, and in a
    thread it would hold the interpreter the animation runs on.
    """

    enabled = True

    def __init__(self) -> None:
        self.root: Path | None = None
        self.rows: list[dict] = []
        #: See ``usage_ledger.load_groups``.
        self.groups: dict[str, str] = {}
        #: Changes whenever ``rows`` does.
        self.version = 0
        #: Share read by a sweep long enough to be worth showing, else None.
        self.progress: float | None = None
        #: Sizes from the last sweep; see ``usage_ledger.main``.
        self.disk: dict[str, int] = {}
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
                if line.startswith("disk "):
                    self.disk = json.loads(line[5:])
                    continue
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

    def clear_old(self) -> tuple[int, int]:
        """Delete counted subagent transcripts and tool output; slow."""
        ledger = usage_ledger.UsageLedger(self.root)
        gone = ledger.clear(ledger.prunable(
            usage_ledger.project_roots(), usage_ledger.KEEP_DAYS * 86400.0
        ))
        self.disk = {**self.disk, "old_files": 0, "old_bytes": 0}
        self._stamp = 0.0  # measure again
        return gone

    def _publish(self, root: Path) -> None:
        groups = usage_ledger.load_groups(root)
        rows = usage_ledger.load_rows(root, groups)
        if root == self.root:
            self.rows, self.groups = rows, groups
            self.version += 1


feed = CostFeed()


def in_period(rows: list[dict], period: str, today: date | None = None) -> list[dict]:
    today = today or date.today()
    month = today.replace(day=1)
    if period == "today":
        first, last = today, today
    elif period == "last 7 days":
        first, last = today - timedelta(days=6), today
    elif period == "last 30 days":
        first, last = today - timedelta(days=29), today
    elif period == "this month":
        first, last = month, today
    elif period == "last month":
        last = month - timedelta(days=1)
        first = last.replace(day=1)
    else:
        return rows
    low, high = first.isoformat(), last.isoformat()
    return [row for row in rows if low <= row["day"] <= high]


def at_todays_price(rows: list[dict]) -> list[dict]:
    """The rows costed on today's newest model of each family."""
    return [{**row, "usd": row["usd_now"]} for row in rows]


def short_repo(repo: str) -> str:
    """``owner/name`` -> ``name``, and one that is not on GitHub says so."""
    if repo.startswith("(no GitHub) "):
        return f"{repo.removeprefix('(no GitHub) ')} (local)"
    return repo.rsplit("/", 1)[-1]


def ranked_by(
    rows: list[dict], field: str, sort: str = "cost", search: str = ""
) -> list[tuple]:
    """``(name, USD)`` for the repos or sessions matching every word of ``search``.

    A session is also found by any name it used to have.
    """
    words = search.casefold().split()
    text: dict[str, set[str]] = {}
    for row in rows if words else ():
        text.setdefault(row[field], {row[field].casefold()}).add(
            row["session_name"].casefold() if field == "session" else ""
        )
    ranking = [
        (name, usd) for name, usd, *_ in usage_ledger.ranked(rows, field)
        if all(any(word in known for known in text[name]) for word in words)
    ]
    if sort == "A-Z":
        ranking.sort(key=lambda item: short_repo(item[0]).casefold())
    elif sort == "last used":
        last: dict[str, str] = {}
        for row in rows:
            last[row[field]] = max(last.get(row[field], ""), row["day"])
        ranking.sort(key=lambda item: last[item[0]], reverse=True)
    return ranking


def dollars(usd: float) -> str:
    return f"${usd:,.0f}" if usd >= 10 or usd == 0 else f"${usd:,.2f}"


def size_text(size: float) -> str:
    for unit, name in ((1e9, "GB"), (1e6, "MB"), (1e3, "KB")):
        if size >= unit:
            return f"{size / unit:.{1 if unit == 1e9 else 0}f} {name}"
    return f"{size:.0f} B"


def short_path(path: Path) -> str:
    """The path with ``~`` for the home folder, which also names the user."""
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def disk_text(disk: dict[str, int], root: Path | None, narrow: bool,
              colours: Palette) -> Text:
    """Where the logs are, how big, and what can go."""
    text = Text(no_wrap=True, overflow="ellipsis")
    if not disk or root is None:
        text.append(
            "Reading Claude's logs once to build the usage log…", style=colours.track
        )
        return text
    kinds = (("chats", "chats"), ("subagents", "subagents"), ("tools", "tool output"))
    total = sum(disk[key] for key, _ in kinds)
    text.append("Claude's logs  ", style=colours.muted)
    text.append(f"{size_text(total)}", style=colours.foreground)
    text.append(
        f"  {short_path(get_claude_config_home() / 'projects')}", style=colours.track
    )
    if not narrow:
        text.append("  (" + " · ".join(
            f"{name} {size_text(disk[key])}" for key, name in kinds
        ) + ")", style=colours.track)
    if disk["old_bytes"]:
        text.append("\n" if narrow else "  ")
        text.append(f"x: clear {size_text(disk['old_bytes'])}", style=colours.sev_warn)
        text.append(
            f" older than {usage_ledger.KEEP_DAYS} days", style=colours.track
        )
    text.append("\nUsage log      ", style=colours.muted)
    text.append(f"{size_text(disk['log'])}", style=colours.foreground)
    text.append(f"  {short_path(root)}", style=colours.track)
    if not narrow:
        text.append("  (every cost shown here; keep it)", style=colours.track)
    return text


def _tokens(count: float) -> str:
    for size, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if count >= size:
            return f"{count / size:.1f}{unit}"
    return f"{count:.0f}"


def stand_ins(rows: list[dict]) -> dict[tuple[str, str], str]:
    """``project 1``, ``session 1`` and so on, by cost over the whole log.

    From the whole log so that each keeps its number in every period.
    """
    return {
        (field, name): f"{word} {rank}"
        for field, word in (("repo", "project"), ("session", "session"))
        for rank, (name, *_) in enumerate(usage_ledger.ranked(rows, field), 1)
    }


def _heading(
    field: str, name: str | None, hidden: dict[tuple[str, str], str] | None
) -> str:
    if name is None:
        return f"all {field}s"
    return hidden.get((field, name), field) if hidden is not None else name


def _rate_leaves(rows: list[dict], today: bool) -> list[tuple[str, str]]:
    """``(model, "$in/$out/$cache read")`` for each price the rows used."""
    if today:
        newest = {successor(row["model"]) for row in rows} - {None}
        return [(model_label(name), _rates(PRICES[name])) for name in sorted(newest)]
    seen: dict[tuple, str] = {}
    for row in rows:
        if row["usd_per_mtok"]:
            key = (row["model"], tuple(row["usd_per_mtok"]))
            seen[key] = max(seen.get(key, ""), row["day"])
    out = []
    for (model, rates), last in sorted(seen.items(), key=lambda item: item[0][0]):
        later = any(m == model and day > last for (m, _), day in seen.items())
        name = model_label(model) + (f" to {last[5:]}" if later else "")
        out.append((name, _rates(rates)))
    return out


def _rates(rates) -> str:
    return "/".join(f"${rate:g}" for rate in rates)


def detail_text(
    rows: list[dict], field: str, chosen: str | None, width: int, colours: Palette,
    *, today: bool = False, hidden: dict[tuple[str, str], str] | None = None,
) -> Text:
    """One repo's or session's spend as a folder tree: models, months, the
    sessions in the repo or the repos of the session, and who ran it.

    ``today`` says the rows are at today's price, so each model is shown with
    the one it was costed on. ``hidden`` (see ``stand_ins``) is given when no
    project or session may be named.
    """
    whole = sum(row["usd"] for row in rows)
    rows = [row for row in rows if chosen is None or row[field] == chosen]
    usd = sum(row["usd"] for row in rows)
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(_heading(field, chosen, hidden), style=f"bold {colours.foreground}")
    text.append(f"   {dollars(usd)}", style=f"bold {colours.sev_ok}")
    if chosen is not None and whole:
        text.append(f"   {usd / whole:.1%}", style=colours.muted)
    text.append(
        f"\n{sum(row['requests'] for row in rows):,} requests"
        f" · {_tokens(sum(row['tokens'] for row in rows))} tokens\n",
        style=colours.track,
    )
    if not rows:
        return text
    agent = {True: "subagents", False: "main chats"}
    other = "repo" if field == "session" else "session"

    def model_name(model: str) -> str:
        newest = successor(model)
        label = model_label(model)
        if not today or newest is None or model_label(newest) == label:
            return label
        return f"{label} → {model_label(newest).partition(' ')[2]}"

    branches: list[tuple[str, list[tuple[str, float]]]] = [
        ("models", [(model_name(name), cost) for name, cost, *_ in
                    usage_ledger.ranked(rows, "model")]),
        ("months", sorted(((name, cost) for name, cost, *_ in
                           usage_ledger.ranked(rows, "month")), reverse=True)),
        (f"{other}s", [
            (_heading(other, item, hidden) if hidden is not None or other == "session"
             else short_repo(item), cost)
            for item, cost, *_ in usage_ledger.ranked(rows, other)
        ]),
        ("run by", [(agent[name], cost) for name, cost, *_ in
                    usage_ledger.ranked(rows, "agent")]),
    ]
    names = usage_ledger.ranked(rows, "session_name")
    if field == "session" and chosen is not None and len(names) > 1 and hidden is None:
        branches.insert(3, ("names", [(name, cost) for name, cost, *_ in names]))
    bar = _BAR_W if width >= 56 else 0
    name_w = max(10, min(30, width - 7 - 9 - 6 - (bar + 2 if bar else 0)))
    for index, (branch, leaves) in enumerate(branches):
        last = False  # the prices close the tree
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
    text.append("\n└─ ", style=colours.track)
    text.append("prices/", style=f"bold {colours.accent}")
    text.append("  $/M in/out/cache read", style=colours.track)
    rates = _rate_leaves(rows, today)
    rate_w = max((len(name) for name, _ in rates), default=0)
    for position, (name, price) in enumerate(rates):
        text.append(
            "\n   " + ("└─ " if position == len(rates) - 1 else "├─ "),
            style=colours.track,
        )
        text.append(f"{name:<{rate_w}}", style=colours.foreground)
        text.append(f"  {price}", style=colours.sev_ok)
    return text


def model_hues(rows: list[dict], dark: bool) -> dict[str, str]:
    """A colour for each of the dearest models, oldest first; the rest share grey.

    Taken from the whole log, so a model keeps its colour whichever repo or
    period is on screen.
    """
    first: dict[str, str] = {}
    for row in rows:
        first[row["model"]] = min(first.get(row["model"], "9"), row["day"])
    dearest = [name for name, *_ in usage_ledger.ranked(rows, "model")[:len(_HUES)]]
    return {
        name: hue[0 if dark else 1]
        for name, hue in zip(sorted(dearest, key=lambda name: first[name]), _HUES)
    }


def _tick(top: float) -> float:
    """A round step that cuts ``top`` into about four."""
    power = 10 ** math.floor(math.log10(top / 4))
    return next(power * m for m in (1, 2, 5, 10) if power * m >= top / 4)


def daily_text(
    rows: list[dict], field: str, chosen: str | None, width: int, height: int,
    colours: Palette, hues: dict[str, str],
    *, hidden: dict[tuple[str, str], str] | None = None,
) -> Text:
    """USD per day as stacked columns, one colour per model."""
    rows = [row for row in rows if chosen is None or row[field] == chosen]
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(_heading(field, chosen, hidden), style=f"bold {colours.foreground}")
    text.append(
        f"   {dollars(sum(row['usd'] for row in rows))}", style=f"bold {colours.sev_ok}"
    )
    spent: dict[str, dict[str, float]] = {}
    totals: dict[str, float] = {}
    for row in rows:
        name = row["model"] if row["model"] in hues else _OTHER
        day = spent.setdefault(row["day"], {})
        day[name] = day.get(name, 0.0) + row["usd"]
        totals[name] = totals.get(name, 0.0) + row["usd"]
    by_day = {day: sum(models.values()) for day, models in spent.items()}
    if not by_day or max(by_day.values()) <= 0:
        text.append("\nnothing spent in this period", style=colours.track)
        return text
    order = [name for name in (*hues, _OTHER) if totals.get(name)]
    paint = {**hues, _OTHER: colours.muted}

    room = max(10, width - _AXIS_W - 1)
    last = date.fromisoformat(max(by_day))
    span = (last - date.fromisoformat(min(by_day))).days + 1
    shown = min(span, room)
    days = [(last - timedelta(days=shown - 1 - i)).isoformat() for i in range(shown)]
    slot = min(8, room // shown)
    bar = slot - 1 if slot > 1 else 1
    peak = max(days, key=lambda day: by_day.get(day, 0.0))
    text.append(
        f"\npeak {dollars(by_day.get(peak, 0.0))} on {peak[5:]}"
        f" · {dollars(sum(by_day.get(day, 0.0) for day in days) / shown)} a day"
        + (f" · last {shown} of {span} days" if shown < span else ""),
        style=colours.muted,
    )

    label_w = max(len(model_label(name)) for name in order) + 14
    per_line = max(1, width // label_w)
    legend_h = math.ceil(len(order) / per_line)
    rows_h = max(6, height - 5 - legend_h)
    step = _tick(max(by_day.get(peak, 0.0), 0.01))
    top = math.ceil(by_day[peak] / step - 1e-9) * step
    unit = top / rows_h
    ticks = {
        round(step * n / unit) - 1: step * n for n in range(1, round(top / step) + 1)
    }

    def at(day: str, level: float) -> str | None:
        for name in order:
            level -= spent.get(day, {}).get(name, 0.0)
            if level < 0:
                return name
        return None

    for row in range(rows_h - 1, -1, -1):
        mark = dollars(ticks[row]) if row in ticks else ""
        text.append(f"\n{mark:>{_AXIS_W - 1}} ", style=colours.muted)
        text.append("┤" if mark else "│", style=colours.track)
        for day in days:
            cells = [at(day, (row + (k + 0.5) / 8) * unit) for k in range(8)]
            if cells[0] is None:
                small = row == 0 and by_day.get(day, 0.0) > 0
                text.append(
                    ("▁" if small else " ") * bar,
                    style=paint[max(spent[day], key=spent[day].get)] if small else "",
                )
            else:
                same = next((k for k in range(8) if cells[k] != cells[0]), 8)
                style = paint[cells[0]]
                if same < 8 and cells[same] is not None:
                    style += f" on {paint[cells[same]]}"
                text.append("▁▂▃▄▅▆▇█"[same - 1] * bar, style=style)
            text.append(" " * (slot - bar))
    text.append(f"\n{'$0':>{_AXIS_W - 1}} └" + "─" * (shown * slot), style=colours.track)
    axis = [" "] * (shown * slot)
    every = math.ceil(7 / slot)
    for index in range(0, shown, every):
        if index * slot + 5 <= len(axis) or index == 0:
            axis[index * slot:index * slot + 5] = days[index][5:]
    text.append("\n" + " " * (_AXIS_W + 1) + "".join(axis), style=colours.muted)
    for index, name in enumerate(order):
        text.append("\n" if index % per_line == 0 else "")
        text.append("■ ", style=paint[name])
        label = name if name == _OTHER else model_label(name)
        text.append(f"{label:<{label_w - 13}}", style=colours.foreground)
        text.append(f"{dollars(totals[name]):>9}  ", style=colours.muted)
    return text


class CostsScreen(Screen):
    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("c,q", "app.pop_screen", show=False),
        Binding("d", "daily", "Daily / tree"),
        Binding("g", "list", "Repos / sessions"),
        Binding("slash", "search", "Search"),
        Binding("s", "sort", "Sort"),
        Binding("p", "price", "Then / now"),
        Binding("e", "names", "Hide names"),
        Binding("x", "clear", "Clear old logs"),
        Binding("left", "period(-1)", "Period"),
        Binding("right", "period(1)", "Period", show=False),
        Binding("space", "more", "Scroll"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._period = 0
        self._sort = 0
        self._list = 0
        self._today = False
        self._daily = False
        self._search = ""
        self._names: list[str | None] = []
        self._drawn: tuple | None = None

    def compose(self) -> ComposeResult:
        yield Static("", id="costs-title")
        with Horizontal(id="costs-body"):
            with Vertical(id="costs-left"):
                yield Input(placeholder="name", id="costs-search")
                yield OptionList(id="costs-repos")
            with VerticalScroll(id="costs-detail", can_focus=False):
                yield Static("", id="costs-tree")
        yield Static("", id="costs-disk")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(Input).display = False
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

    def action_price(self) -> None:
        self._today = not self._today
        self._refresh_all()

    def action_clear(self) -> None:
        """Offer to delete the old logs whose cost is in the usage log."""
        size, files = feed.disk.get("old_bytes", 0), feed.disk.get("old_files", 0)
        if not size:
            self.notify("Nothing old to clear")
            return
        self.app.push_screen(
            ConfirmModal(
                f"Delete {files:,} old log files, {size_text(size)}?\n\n"
                "These are subagent transcripts and saved tool output untouched "
                f"for {usage_ledger.KEEP_DAYS} days. Their cost is already in the "
                "usage log. Your main chats stay, so --resume still works.\n\n"
                "This cannot be undone.",
                title="Clear old logs",
                yes_label="Delete",
            ),
            self._clear,
        )

    def _clear(self, confirmed: bool | None) -> None:
        if not confirmed:
            return

        def work() -> None:
            gone, freed = feed.clear_old()
            self.app.call_from_thread(
                self.app.notify, f"Deleted {gone:,} files, {size_text(freed)}"
            )

        self.run_worker(work, thread=True, exclusive=True, group="clear")

    def _offer_once(self) -> None:
        """The first time there is a lot to clear, ask without being asked."""
        if feed.disk.get("old_bytes", 0) < _OFFER_BYTES or feed.root is None:
            return
        offered = feed.root.parent / "cache" / "log-cleanup-offered"
        if self.app.screen is not self or offered.exists():
            return
        try:
            offered.parent.mkdir(parents=True, exist_ok=True)
            offered.touch()
        except OSError:
            return  # unable to remember it, so never nag
        self.action_clear()

    def action_names(self) -> None:
        self.app.toggle_names()
        self._refresh_all()

    def action_list(self) -> None:
        """Repos on the left, or the sessions the work was done in."""
        self._list = (self._list + 1) % len(LISTS)
        self._names = []  # a repo is not a session: start from the top
        self.query_one("#costs-detail").scroll_home(animate=False)
        self._refresh_all()

    def _hidden(self) -> dict[tuple[str, str], str] | None:
        return stand_ins(feed.rows) if self.app.hide_names else None

    def action_daily(self) -> None:
        self._daily = not self._daily
        self.query_one("#costs-detail").scroll_home(animate=False)
        self._show_detail()

    def action_sort(self) -> None:
        self._sort = (self._sort + 1) % len(SORTS)
        self._refresh_all()

    def action_search(self) -> None:
        box = self.query_one(Input)
        box.display = True
        box.focus()

    def action_back(self) -> None:
        """Out of the search first, then out of the screen."""
        box = self.query_one(Input)
        if box.display:
            box.value = ""
            box.display = False
            self.query_one(OptionList).focus()
        else:
            self.app.pop_screen()

    def on_input_changed(self, event: Input.Changed) -> None:
        self._search = event.value
        self._refresh_all()
        # Straight to the best match: the point of a search is its detail.
        found = len(self._names) > 1 and bool(event.value.strip())
        self.query_one(OptionList).highlighted = 1 if found else 0

    def on_input_submitted(self, _event) -> None:
        self.query_one(OptionList).focus()

    def on_key(self, event) -> None:
        """Arrows still pick a repo while the search box has the keyboard."""
        if self.focused is self.query_one(Input) and event.key in ("up", "down"):
            listing = self.query_one(OptionList)
            (listing.action_cursor_up if event.key == "up"
             else listing.action_cursor_down)()
            event.stop()

    def action_more(self) -> None:
        """Page through the tree; from the end, back to the top."""
        pane = self.query_one("#costs-detail")
        if pane.scroll_y >= pane.max_scroll_y:
            pane.scroll_home(animate=False)
        else:
            pane.scroll_page_down(animate=False)

    def _rows(self) -> list[dict]:
        rows = in_period(feed.rows, PERIODS[self._period])
        return at_todays_price(rows) if self._today else rows

    def _refresh_all(self) -> None:
        feed.poll()
        colours = Palette.from_theme(self.app.current_theme)
        rows = self._rows()
        title = Text(no_wrap=True, overflow="ellipsis")
        if not self.has_class("narrow"):
            title.append("Costs  ", style=f"bold {colours.foreground}")
        title.append(
            dollars(sum(row["usd"] for row in rows)), style=f"bold {colours.sev_ok}"
        )
        title.append(f"  ← {PERIODS[self._period]} →", style=colours.accent)
        if feed.progress is not None:
            title.append(f"  counting {feed.progress:.0%}", style=colours.sev_warn)
        title.append(
            "  now: on today's models" if self._today else "  then: price of the day",
            style=colours.sev_warn if self._today else colours.muted,
        )
        title.append(
            f"  {LISTS[self._list]}s by {SORTS[self._sort]}", style=colours.muted
        )
        title.append("  not a bill", style=colours.track)
        self.query_one("#costs-title", Static).update(title)
        self.query_one("#costs-disk", Static).update(disk_text(
            feed.disk, feed.root, self.has_class("narrow"), colours
        ))
        self._offer_once()
        drawn = (
            feed.version, self._period, self.app.theme,
            self._today, self._sort, self._search, self.app.hide_names, self._list,
        )
        if drawn != self._drawn:
            self._drawn = drawn
            self._fill_list(rows, colours)
        self._show_detail()

    def _fill_list(self, rows: list[dict], colours: Palette) -> None:
        """Rebuild the list with the same line still highlighted."""
        listing = self.query_one(OptionList)
        chosen = self._chosen()
        field = LISTS[self._list]
        ranking = ranked_by(rows, field, SORTS[self._sort], self._search)
        if chosen is not None and not self._search and all(
            name != chosen for name, _ in ranking
        ):
            ranking.append((chosen, 0.0))  # idle this period, still picked
        whole = sum(row["usd"] for row in rows)
        width = max(24, listing.content_size.width or 40)
        hidden = self._hidden()
        self.query_one(Input).password = hidden is not None
        prompts = []
        for name, usd in [(f"all {field}s", whole)] + [
            (short_repo(name) if hidden is None and field == "repo"
             else _heading(field, name, hidden), usd)
            for name, usd in ranking
        ]:
            line = Text(no_wrap=True)
            label = Text(name, style=colours.foreground)
            label.truncate(max(8, width - 17), overflow="ellipsis", pad=True)
            line.append_text(label)
            line.append(f"{dollars(usd):>10}", style=colours.sev_ok)
            line.append(f"{usd / whole if whole else 0:>5.0%}", style=colours.muted)
            prompts.append(line)
        self._names = [None, *(name for name, _ in ranking)]
        listing.clear_options()
        listing.add_options(prompts)
        listing.highlighted = (
            self._names.index(chosen) if chosen in self._names else 0
        )

    def _chosen(self) -> str | None:
        index = self.query_one(OptionList).highlighted
        if index is None or index >= len(self._names):
            return None
        return self._names[index]

    def on_option_list_option_highlighted(self, _event) -> None:
        self.query_one("#costs-detail").scroll_home(animate=False)
        self._show_detail()

    def _show_detail(self) -> None:
        pane = self.query_one("#costs-detail")
        theme = self.app.current_theme
        colours = Palette.from_theme(theme)
        tree = self.query_one("#costs-tree", Static)
        width = tree.size.width or max(20, pane.content_size.width - 1)
        if self._daily:
            text = daily_text(
                self._rows(), LISTS[self._list], self._chosen(), width,
                pane.content_size.height or 24, colours, model_hues(feed.rows, theme.dark), hidden=self._hidden(),
            )
        else:
            text = detail_text(
                self._rows(), LISTS[self._list], self._chosen(), width, colours,
                today=self._today, hidden=self._hidden(),
            )
        tree.update(text)
