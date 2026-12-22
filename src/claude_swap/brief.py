"""The compact, percent-first layout, and the wording of the reset plan.

ONE BUILDER, TWO PAINTERS. The live screen paints Rich text from a palette and
``cfuel list`` prints ANSI, and both have to say the same thing at the same
width, so a line here is a list of ``(text, tone)`` spans and each surface maps
the tones to its own colours.

WHAT A NARROW TERMINAL KEEPS is decided once, in this order: the percentages,
when each account refills, the reset it holds and what to do with it — and the
account's name last, because the number beside the percent already identifies
it. On a phone the full tree spent its forty columns on an email address and
its own organization's copy of it, and pushed every figure off the edge.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from unicodedata import east_asian_width

from claude_swap import oauth
from claude_swap.reset_plan import (
    BURN,
    KEEP,
    NEGLIGIBLE_PCT,
    PRESS,
    WAIT,
    PlanAccount,
    Projection,
    ResetAdvice,
    ResetPlan,
    soonest_reset,
    weekly_reset_ts,
)

#: Below this many columns the full account tree no longer fits.
NARROW_BELOW = 100

#: ``(text, tone)``. Tones: strong, plain, muted, track, accent, ok, warn, crit.
Span = tuple[str, str]
Line = list[Span]


def cells(text: str) -> int:
    """Terminal columns ``text`` occupies (CJK is two each)."""
    return sum(2 if east_asian_width(ch) in "WF" else 1 for ch in text)


def fit(line: Line, width: int) -> Line:
    """``line`` cut to ``width`` columns, with an ellipsis where it was cut."""
    if sum(cells(text) for text, _ in line) <= width:
        return line
    room = max(0, width - 1)
    out: Line = []
    for text, tone in line:
        kept = ""
        for ch in text:
            size = cells(ch)
            if size > room:
                out.append((kept + "…", tone))
                return out
            kept += ch
            room -= size
        out.append((kept, tone))
    return out


def span_text(seconds: float) -> str:
    """``45m`` / ``14h`` / ``3d16h`` / ``12d``: at most two units, no spaces."""
    seconds = max(0.0, seconds)
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    days, hours = int(seconds // 86400), int(seconds % 86400 // 3600)
    return f"{days}d{hours}h" if hours and days < 10 else f"{days}d"


def one_unit(seconds: float) -> str:
    """``3d`` / ``14h`` / ``45m``: the coarsest unit alone."""
    text = span_text(seconds)
    return text.split("d")[0] + "d" if "d" in text else text


def clock_text(ts: float, *, now: float | None = None) -> str:
    """``12/25 Fri 15:59``, in local time.

    With ``now``, the date is dropped while the weekday alone is unambiguous.
    """
    when = datetime.fromtimestamp(ts)
    if now is not None and 0 <= ts - now < 6 * 86400:
        return f"{when:%a %H:%M}"
    return f"{when.month}/{when.day} {when:%a %H:%M}"


def _pct_tone(pct: float, threshold: float) -> str:
    if pct >= threshold:
        return "crit"
    return "warn" if pct >= 80 else "ok"


def _scoped(usage: dict | None) -> list[tuple[str, float]]:
    return [
        (name, pct)
        for name, pct, _ in oauth.relevant_windows(usage, ("all",))
        if name not in ("5h", "7d")
    ]


_DO: dict[str, Span] = {
    PRESS: ("PRESS", "crit"),
    BURN: ("use", "ok"),
    WAIT: ("wait", "muted"),
    KEEP: ("keep", "track"),
}


def table_lines(
    accounts: Sequence[PlanAccount],
    plan: ResetPlan,
    now: float,
    *,
    threshold: float,
    width: int,
    selected: str | None = None,
    dead: frozenset[str] = frozenset(),
) -> list[Line]:
    """One line per account, percent first.

    ::

             7d Fable refill reset
        ▶ 8  69%  63%  5d15h    3d use   dev8
          2  99%  41%  5d5h     3d PRESS dev4
    """
    has_5h = any(
        isinstance((a.usage or {}).get("five_hour"), dict) for a in accounts
    )
    scoped_name = next(
        (name for a in accounts for name, _ in _scoped(a.usage)), None
    )
    number_width = max((len(a.number) for a in accounts), default=1)
    head = " " * (number_width + 2)
    if has_5h:
        head += f"{'5h':>5}"
    head += f"{'7d':>5}"
    if scoped_name:
        head += f" {scoped_name[:5]:>5}"
    # The tightest screens keep one unit of the countdown, so the row still
    # ends with a name instead of an ellipsis.
    tight = width < 44
    refill_width = 4 if tight else 6
    head += f" {'in' if tight else 'refill':>{refill_width}} {'reset':>5}"
    lines: list[Line] = [[(head, "track")]]
    for account in accounts:
        usage = account.usage
        cursor = account.number == selected
        mark = "▶ " if account.is_active else "› " if cursor else "  "
        line: Line = [
            (mark, "accent"),
            (
                f"{account.number:>{number_width}}",
                "accent" if account.is_active or cursor else "strong",
            ),
        ]
        windows = {
            name: pct for name, pct, _ in oauth.relevant_windows(usage, ("all",))
        }
        columns = ["5h"] if has_5h else []
        columns.append("7d")
        if scoped_name:
            columns.append(scoped_name)
        for name in columns:
            size = 6 if name == scoped_name else 5
            pct = windows.get(name)
            if pct is not None:
                cell = (f"{pct:.0f}%", _pct_tone(pct, threshold))
            elif name == "5h" and oauth.has_no_session_limit(usage):
                cell = ("-", "track")  # no such limit on this plan
            else:
                cell = ("?", "track")
            line.append((f"{cell[0]:>{size}}", cell[1]))
        refill = weekly_reset_ts(usage, now)
        when = "-" if refill is None else (
            one_unit(refill - now) if tight else span_text(refill - now)
        )
        line.append((
            f" {when:>{refill_width}}", "muted"
        ))
        held = soonest_reset(usage, now)
        note = "-"
        if held is not None:
            left, expires = held
            note = "yes" if expires is None else one_unit(expires - now)
            if left > 1:
                note = f"{left}×{note}"
        line.append((f" {note:>5} ", "muted" if held else "track"))
        advice = plan.by_number.get(account.number)
        if account.number in dead:
            line.append((f"{'LOGIN':<5}", "crit"))
        elif advice is not None:
            text, tone = _DO[advice.kind]
            line.append((f"{text:<5}", tone))
        else:
            line.append((" " * 5, "track"))
        used = sum(cells(text) for text, _ in line)
        room = width - used - 1
        email = account.label if "@" in account.label else ""
        name = email if email and cells(email) <= room else account.label.split("@")[0]
        line.append((f" {name}", "plain" if account.is_active else "muted"))
        if account.disabled:
            line.append((" off", "track"))
        lines.append(fit(line, width))
    return lines


def _short(label: str) -> str:
    return label.split("@", 1)[0]


def _who(item: ResetAdvice) -> str:
    what = " Fable" if item.window == "Fable" else ""
    return f"{item.number} {_short(item.label)}{what}"


def _press_reason(item: ResetAdvice, now: float) -> str:
    if item.fleet_dry:
        return "every account is spent"
    if item.last_call and item.expires_ts is not None:
        return f"expires in {span_text(item.expires_ts - now)}"
    return ""


def plan_lines(
    plan: ResetPlan,
    now: float,
    *,
    threshold: float,
    width: int,
    narrow: bool,
    pct_per_s: float | None = None,
    outlook: Projection | None = None,
    average_pct_per_s: float | None = None,
) -> list[Line]:
    """What to do with the resets, most urgent first; empty without any.

    Wide terminals get the reason beside each instruction; narrow ones get the
    instruction, since the table under it already carries the numbers.
    """
    press, burn, wait = plan.of(PRESS), plan.of(BURN), plan.of(WAIT)
    if not (press or burn or wait or outlook):
        return []
    lines: list[Line] = []

    def lead(word: str, tone: str) -> Span:
        return (f"{word} " if narrow else f"{word:<7}", tone)

    for item in press:
        line: Line = [
            lead("PRESS", "crit"),
            (_who(item), "strong"),
            (f" {item.used_pct:.0f}%", "crit"),
        ]
        reason = _press_reason(item, now)
        if reason:
            line.append((f" {reason}", "warn"))
        if item.is_active:
            line.append((" type /limit-reset", "accent"))
            if not narrow:
                line.append((" in Claude Code, no switch", "muted"))
        elif not narrow:
            line.append((
                f"  cfuel run {item.number} → /limit-reset", "accent",
            ))
            line.append((", or claude.ai → Settings → Usage", "muted"))
            if item.refill_ts is not None and not reason:
                line.append((
                    f"   date stays {clock_text(item.refill_ts)}", "muted"
                ))
        lines.append(line)
    if narrow and any(not item.is_active for item in press):
        lines.append([("  cfuel run N → /limit-reset", "muted")])

    if burn:
        line = [lead("use up", "ok")]
        for index, item in enumerate(burn):
            if index:
                line.append((" → ", "track"))
            line.append((item.number if narrow else _who(item), "strong"))
            if not narrow:
                line.append((f" {item.used_pct:.0f}%", "muted"))
        ends = [item.expires_ts for item in burn if item.expires_ts is not None]
        if ends:
            line.append((
                f", by {clock_text(min(ends), now=now)}" if narrow
                else f"   press each once spent, by {clock_text(min(ends))}"
                f" ({span_text(min(ends) - now)})",
                "muted",
            ))
        lines.append(line)

    if wait:
        line = [lead("wait", "muted")]
        ordered = sorted(wait, key=lambda item: item.refill_ts or 0.0)
        for index, item in enumerate(ordered):
            if index:
                line.append((" · ", "track"))
            line.append((item.number if narrow else _who(item), "strong"))
            if item.refill_ts is not None:
                line.append((f" {span_text(item.refill_ts - now)}", "muted"))
        if not narrow:
            line.append((
                "   do not press yet: these refill by themselves first", "muted"
            ))
        lines.append(line)

    after = _after_active(plan, threshold, pct_per_s, narrow, outlook) if (
        press or burn or wait
    ) else []
    if after:
        lines.append([lead("next", "muted"), *after])
    if outlook is not None and average_pct_per_s:
        lines.append([
            lead("pace", "muted"),
            *_outlook(outlook, average_pct_per_s, narrow),
        ])
    if not narrow:
        # The burn readout's own gutter, so the two read as one block.
        lines = [
            [("reset " if not index else " " * 6, "muted"), *line]
            for index, line in enumerate(lines)
        ]
    return [fit(line, width) for line in lines]


def _outlook(outlook: Projection, rate: float, narrow: bool) -> Line:
    """How much this speed wastes, and the speed that would not.

    The target is given as a speed as well as a multiple: "1% every 385s" is
    the figure the burn line above is already showing, so reaching it can be
    checked by looking up one row.
    """
    pct = outlook.wasted_pct
    target = "" if outlook.factor is None else f"{1 / (rate * outlook.factor):.0f}s"
    if pct <= NEGLIGIBLE_PCT:
        if narrow:
            return [("wastes 0%", "ok"), (f" · min 1%/{target}", "muted")]
        return [
            ("wastes 0%", "ok"),
            (" of the next 7 days at this speed (30 min average"
             f" 1%/{1 / rate:.0f}s) · can slow to 1% every {target}", "muted"),
        ]
    tone = "warn" if pct < 15 else "crit"
    line: Line = [(f"wastes {pct:.0f}%", tone)]
    if not narrow:
        line.append((
            f" of the next 7 days ({outlook.wasted:.0f} of {outlook.budget:.0f}"
            f" points, 30 min average 1%/{1 / rate:.0f}s)", "muted",
        ))
    if outlook.factor is None:
        line.append((" · no speed saves it all", "muted"))
        return line
    line.append((
        f" → {outlook.factor:.1f}×" if narrow
        else f" → speed up {outlook.factor:.1f}×", "accent",
    ))
    line.append((
        f" (1%/{target})" if narrow else f" to 1% every {target}", "accent"
    ))
    return line


def eta_text(
    used: float | None, threshold: float, pct_per_s: float | None
) -> str:
    """``2.8h`` until ``used`` reaches ``threshold``; empty when unknown."""
    if used is None or not pct_per_s or pct_per_s <= 0 or used >= threshold:
        return ""
    hours = (threshold - used) / pct_per_s / 3600.0
    if hours < 1:
        return f"{max(1, round(hours * 60))}m"
    return f"{hours:.1f}h" if hours < 24 else f"{hours / 24:.0f}d"


def _after_active(
    plan: ResetPlan, threshold: float, pct_per_s: float | None, narrow: bool,
    outlook: Projection | None,
) -> Line:
    """What happens when the active account is spent."""
    active = plan.active
    if active is None:
        return []
    mine = plan.by_number.get(active.number)
    if mine is not None and mine.kind == PRESS:
        return []  # already the first line
    eta = eta_text(plan.active_used, threshold, pct_per_s)
    line: Line = [
        (active.number if narrow else f"{active.number} {_short(active.label)}", "strong"),
        # The narrow burn line right above already says when.
        (f" spent{f' in {eta}' if eta and not narrow else ''} → ", "muted"),
    ]
    if mine is not None and mine.kind == BURN and plan.next_number is None:
        line.append(("/limit-reset", "accent"))
        if not narrow:
            line.append((" there keeps it going", "muted"))
    elif mine is not None and mine.kind == BURN:
        target = plan.next_number if narrow else (
            f"{plan.next_number} {_short(plan.next_label)}"
        )
        if outlook is not None and not outlook.should_move:
            line.append(("/limit-reset", "accent"))
            line.append((
                f", else {target}" if narrow
                else f" there keeps it going, no switch (else {target})", "muted",
            ))
        elif outlook is not None:
            line.append((target, "strong"))
            line.append((f", then reset {active.number}", "accent"))
            if not narrow:
                line.append((
                    f"   (resetting first and staying wastes "
                    f"{outlook.stay_cost:.0f} points more)", "muted",
                ))
        else:
            # No measured speed to price the choice with: state both.
            line.append((target, "strong"))
            line.append((
                ", or /limit-reset" if narrow
                else ", or /limit-reset there to stay without a switch", "muted",
            ))
    elif plan.next_number:
        line.append((f"{plan.next_number} {_short(plan.next_label)}", "strong"))
    else:
        line.append(("nothing else has quota left", "warn"))
    return line
