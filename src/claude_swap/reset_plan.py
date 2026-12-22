"""What to do with the limit resets each account holds, and in what order.

A LIMIT RESET REFILLS THE WINDOW BUT DOES NOT MOVE ITS DATE. Claude Code says
so itself ("your weekly reset day stays …") and it was observed live: an
account went from 99% to 0% with its weekly reset still on the same Saturday.
Everything here follows from that one fact:

- Quota burned BEFORE a reset is used comes back for free, so an account that
  holds an expiring reset has an earlier deadline than its weekly window says:
  whatever is not burned by the reset's own expiry is refill that was thrown
  away. :func:`spend_by_ts` is that deadline, and the switching engine ranks
  by it.
- Once an account is spent, waiting gains nothing. The refilled tank dies on
  the same day either way, so pressing sooner only leaves longer to burn it.
- If the window refills BY ITSELF before the reset expires, pressing first
  buys a tank that is about to be handed over free. Wait, burn that one, and
  press afterwards.

Pure arithmetic over usage dicts: no I/O, no rendering. The engine, the live
view and ``cfuel list`` all read this module, so the advice on screen and the
account the engine moves to can never disagree.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from claude_swap import oauth
from claude_swap.poll_policy import parse_reset_ts

PRESS = "press"  # use the reset now
BURN = "burn"  # spend the account first, then use the reset
WAIT = "wait"  # the window refills by itself before the reset expires
KEEP = "keep"  # no deadline pressure; hold it for when it is needed

#: At or above this an account counts as spent for the purpose of pressing.
#: Below the switch threshold on purpose: on the active account it is what
#: turns "press" on BEFORE the engine reaches the threshold and moves away,
#: and a move costs the running sessions their connection while the last few
#: points cost almost nothing.
SPENT_PCT = 95.0

#: This close to the expiry a reset is worth pressing on anything used at all.
LAST_CALL_S = 3 * 3600.0

#: Room needed after the natural refill to burn a tank before the reset
#: expires. With less than this (and more time before the refill than after
#: it) press first: either way one tank has to be burned to earn one refill,
#: and before the refill there is longer to do it. A day, because a tank takes
#: half of one or more and other accounts want the same hours — replaying a
#: real fleet with 12h here lost up to 7% that a day's room did not.
WAIT_ROOM_S = 24 * 3600.0

_WEEK_S = 7 * 86400.0


@dataclass(frozen=True)
class PlanAccount:
    """The facts the plan needs about one account."""

    number: str
    label: str
    usage: dict | None
    is_active: bool = False
    disabled: bool = False


@dataclass(frozen=True)
class ResetAdvice:
    """What to do with the soonest-expiring reset one account holds."""

    number: str
    label: str
    kind: str  # PRESS | BURN | WAIT | KEEP
    window: str  # "7d", or "Fable" for a Fable-only reset
    used_pct: float
    expires_ts: float | None
    refill_ts: float | None  # when the window refills by itself
    is_active: bool = False
    last_call: bool = False  # pressing only because the reset is about to expire
    fleet_dry: bool = False  # pressing only because no account has quota left


@dataclass(frozen=True)
class ResetPlan:
    """The whole fleet's advice, plus where the engine goes next."""

    advice: tuple[ResetAdvice, ...] = ()
    next_number: str | None = None
    next_label: str = ""
    active: PlanAccount | None = None
    active_used: float | None = None
    by_number: dict[str, ResetAdvice] = field(default_factory=dict)

    def of(self, kind: str) -> list[ResetAdvice]:
        return [item for item in self.advice if item.kind == kind]


@dataclass(frozen=True)
class Projection:
    """What a week at one steady speed leaves unspent.

    Points are percent of ONE account's weekly window, so a fleet's budget is
    routinely several hundred of them.
    """

    wasted: float  # points that expire unspent, resets included
    budget: float  # points that expire within the horizon
    by_account: dict[str, float]  # the wasted points, by whose they are
    #: How many times this speed it takes to waste (almost) nothing. Below 1
    #: there is slack; ``None`` when no speed would do.
    factor: float | None
    #: Points lost on top by using the active account's reset and STAYING on
    #: it, instead of letting the engine move on and resetting it from behind.
    stay_cost: float = 0.0

    @property
    def should_move(self) -> bool:
        """Staying saves one switch; this says it is not worth it."""
        return self.stay_cost >= STAY_COST_PTS

    @property
    def wasted_pct(self) -> float:
        return 100.0 * self.wasted / self.budget if self.budget > 0 else 0.0


def move_on(plan: ResetPlan) -> ResetPlan:
    """The same plan, with the active account's reset left until it is behind.

    Pressed while it is active, the engine would sit on the refilled tank and
    never reach the accounts that have to be spent first.
    """
    active = plan.active
    if active is None or plan.next_number is None:
        return plan
    item = plan.by_number.get(active.number)
    if item is None or item.kind != PRESS or item.last_call or item.fleet_dry:
        return plan
    held = replace(item, kind=BURN)
    return replace(
        plan,
        advice=tuple(held if entry is item else entry for entry in plan.advice),
        by_number={**plan.by_number, active.number: held},
    )


def _window(usage: dict | None, fable: bool) -> tuple[float, float | None] | None:
    """``(pct, resets_ts)`` of the window a reset refills, or ``None``."""
    if not isinstance(usage, dict):
        return None
    if fable:
        window = next(
            (
                w for w in usage.get("scoped") or []
                if isinstance(w, dict) and str(w.get("name", "")).lower() == "fable"
            ),
            None,
        )
    else:
        window = usage.get("seven_day")
    if not isinstance(window, dict):
        return None
    pct = window.get("pct")
    if not isinstance(pct, (int, float)) or isinstance(pct, bool):
        return None
    return float(pct), parse_reset_ts(window.get("resets_at"))


def _grant(usage: dict | None, key: str, now: float) -> tuple[int, float | None] | None:
    """``(resets left, soonest future expiry)`` for one bucket, or ``None``."""
    bucket = usage.get(key) if isinstance(usage, dict) else None
    if not isinstance(bucket, dict):
        return None
    left = bucket.get("left")
    if not isinstance(left, int) or isinstance(left, bool) or left <= 0:
        return None
    raw = bucket.get("expires")
    if not isinstance(raw, list):
        # The single-date shape older measurements were stored with.
        raw = [bucket["expires_at"]] if bucket.get("expires_at") else []
    ends = [ts for ts in map(parse_reset_ts, raw) if ts is not None]
    if not ends:
        return left, None
    future = [ts for ts in ends if ts > now]
    # Every known expiry has passed: the stored row is simply older than the
    # grants it describes, and there is nothing left to press.
    return (left, min(future)) if future else None


def soonest_reset(usage: dict | None, now: float) -> tuple[int, float | None] | None:
    """``(how many, soonest expiry)`` of the account-wide resets held."""
    return _grant(usage, "resets", now)


def weekly_reset_ts(usage: dict | str | None, now: float) -> float | None:
    """When the 7-day window refills by itself; ``None`` if unknown or past."""
    window = _window(usage if isinstance(usage, dict) else None, False)
    ts = window[1] if window else None
    return ts if ts is not None and ts > now else None


def spend_by_ts(usage: dict | str | None, now: float) -> float | None:
    """The instant this account's quota should be spent by.

    The weekly reset, or the expiry of a reset it holds when that comes first:
    up to then every point burned is refilled for free, after it none is.
    """
    weekly = weekly_reset_ts(usage, now)
    grant = soonest_reset(usage if isinstance(usage, dict) else None, now)
    expiry = grant[1] if grant else None
    known = [ts for ts in (weekly, expiry) if ts is not None]
    return min(known) if known else None


def _classify(
    used: float, refill: float | None, expires: float | None, now: float
) -> str:
    horizon = (refill if refill is not None else now) + _WEEK_S
    if expires is None or expires >= horizon:
        return KEEP  # a whole further week starts and ends before it expires
    if refill is not None and refill < expires and (
        expires - refill >= min(WAIT_ROOM_S, refill - now)
    ):
        return WAIT
    if used >= SPENT_PCT or (used > 0 and expires - now <= LAST_CALL_S):
        return PRESS
    return BURN


def _advise_one(
    account: PlanAccount, key: str, fable: bool, now: float
) -> ResetAdvice | None:
    grant = _grant(account.usage, key, now)
    window = _window(account.usage, fable)
    if grant is None or window is None:
        return None
    _left, expires = grant
    used, refill = window
    if refill is not None and refill <= now:
        # The stored percent describes a week that is already over.
        used, refill = 0.0, None

    kind = _classify(used, refill, expires, now)
    last_call = kind == PRESS and used < SPENT_PCT
    return ResetAdvice(
        number=account.number,
        label=account.label,
        kind=kind,
        window="Fable" if fable else "7d",
        used_pct=used,
        expires_ts=expires,
        refill_ts=refill,
        is_active=account.is_active,
        last_call=last_call,
    )


def _order_key(item: ResetAdvice) -> tuple:
    inf = float("inf")
    refill = item.refill_ts if item.refill_ts is not None else inf
    expires = item.expires_ts if item.expires_ts is not None else inf
    return (not item.is_active, min(refill, expires), refill)


def next_account(
    accounts: Sequence[PlanAccount],
    now: float,
    threshold: float,
    models: Sequence[str] = (),
) -> PlanAccount | None:
    """Where the engine goes when the active account is spent.

    The engine's own order: soonest spend-by date, then soonest weekly reset,
    then most quota left, among accounts below the threshold.
    """
    inf = float("inf")
    ranked = []
    for account in accounts:
        if account.is_active or account.disabled:
            continue
        headroom = oauth.account_headroom(account.usage, models)
        if headroom is None or headroom <= 0 or 100.0 - headroom >= threshold:
            continue
        spend_by = spend_by_ts(account.usage, now)
        weekly = weekly_reset_ts(account.usage, now)
        ranked.append((
            spend_by if spend_by is not None else inf,
            weekly if weekly is not None else inf,
            -headroom,
            len(ranked),
            account,
        ))
    return min(ranked)[-1] if ranked else None


def build_plan(
    accounts: Sequence[PlanAccount],
    now: float,
    *,
    threshold: float,
    models: Sequence[str] = (),
) -> ResetPlan:
    """Advice for every reset the fleet holds, most urgent first."""
    general: list[ResetAdvice] = []
    fable: list[ResetAdvice] = []
    for account in accounts:
        item = _advise_one(account, "resets", False, now)
        if item is not None:
            general.append(item)
        item = _advise_one(account, "fable_resets", True, now)
        if item is not None:
            fable.append(item)

    active = next((a for a in accounts if a.is_active), None)
    used = _window(active.usage, False) if active else None
    target = next_account(accounts, now, threshold, models)
    active_room = oauth.account_headroom(active.usage, models) if active else None
    dry = (
        target is None
        and active_room is not None
        and 100.0 - active_room >= SPENT_PCT
        and general
        and not any(item.kind == PRESS for item in general)
    )
    if dry:
        # NOTHING LEFT TO BURN ANYWHERE. Holding a reset for a better moment
        # costs the session now. The active account's first (no switch), else
        # the one whose refill lasts longest.
        pick = max(
            range(len(general)),
            key=lambda i: (
                general[i].used_pct >= SPENT_PCT,
                general[i].is_active,
                general[i].refill_ts or 0.0,
            ),
        )
        general[pick] = replace(general[pick], kind=PRESS, fleet_dry=True)

    by_number = {item.number: item for item in fable}
    by_number.update({item.number: item for item in general})
    return ResetPlan(
        advice=tuple(sorted(general + fable, key=_order_key)),
        next_number=target.number if target else None,
        next_label=target.label if target else "",
        active=active,
        active_used=used[0] if used else None,
        by_number=by_number,
    )


#: How far ahead the projection looks: every weekly window ends once in it.
HORIZON_S = _WEEK_S

#: Waste below this share of the budget is rounding, not a reason to hurry.
NEGLIGIBLE_PCT = 1.0

#: Points a saved switch may cost before moving on is the better advice.
STAY_COST_PTS = 5.0

_FASTEST = 64.0
_STRIDE = 1.04


@dataclass
class _Tank:
    number: str
    used: float
    refill: float | None
    expires: list[float]
    is_active: bool


def _simulate(
    tanks: list[_Tank], rate: float, start: float, threshold: float,
    *, stay: bool,
) -> tuple[float, dict[str, float]]:
    """``(budget, wasted points per account)`` after one horizon at ``rate``.

    Plays the plan forward: stay on an account to the threshold, use its reset
    when the plan says so, move to whichever has to be spent soonest. Event to
    event rather than in steps, so the answer has no grid in it.

    ``stay`` is the choice made when the active account is spent and refilled
    by its own reset. Its fresh tank lasts until its weekly date, while other
    accounts may have to be emptied days earlier, so carrying on there can
    cost more than the switch it saves.
    """
    tanks = [replace(tank, expires=list(tank.expires)) for tank in tanks]
    end = start + HORIZON_S
    wasted: dict[str, float] = {}
    budget = sum(
        max(0.0, threshold - tank.used)
        for tank in tanks if tank.refill is not None and tank.refill <= end
    ) + threshold * sum(ts <= end for tank in tanks for ts in tank.expires)
    now = start
    current = next((tank for tank in tanks if tank.is_active), None)

    def lose(tank: _Tank) -> None:
        left = threshold - tank.used
        if left > 0:
            wasted[tank.number] = wasted.get(tank.number, 0.0) + left

    def press(tank: _Tank) -> None:
        lose(tank)  # whatever is unspent is refill this reset never gives
        tank.used = 0.0
        tank.expires.pop(0)

    while now < end:
        for tank in tanks:
            if tank.refill is not None and tank.refill <= now:
                lose(tank)
                tank.used, tank.refill = 0.0, tank.refill + _WEEK_S
            while tank.expires and tank.expires[0] <= now:
                press(tank)
            # Only once spent: the projection's own last call is the expiry
            # itself, since a schedule does not oversleep.
            if tank.used >= threshold and tank.expires and PRESS == _classify(
                tank.used, tank.refill, tank.expires[0], now
            ):
                press(tank)
                if tank is current and not stay:
                    current = None
        if current is None or current.used >= threshold:
            usable = [tank for tank in tanks if tank.used < threshold]
            current = min(
                usable,
                key=lambda tank: (
                    min([ts for ts in (tank.refill, *tank.expires[:1])
                         if ts is not None], default=float("inf")),
                    tank.refill or float("inf"),
                ),
                default=None,
            )
        upcoming = [
            ts for tank in tanks for ts in (tank.refill, *tank.expires[:1])
            if ts is not None and ts > now
        ]
        step = min([end, *upcoming]) - now
        if current is not None:
            # Never a zero step: a float remainder must not stall the clock.
            fill = max(1e-6, (threshold - current.used) / rate)
            if fill <= step:
                step, current.used = fill, threshold
            else:
                current.used += rate * step
        now += step
    return budget, wasted


def project(
    accounts: Sequence[PlanAccount],
    pct_per_s: float | None,
    now: float,
    *,
    threshold: float,
) -> Projection | None:
    """How much of the next week's budget this speed wastes, and the cure.

    Assumes the speed is held around the clock and the resets are used when
    the plan says. ``None`` without a measured rate or anything to lose.
    """
    if not pct_per_s or pct_per_s <= 0:
        return None
    tanks: list[_Tank] = []
    for account in accounts:
        window = _window(account.usage, False)
        if window is None or account.disabled:
            continue
        used, refill = window
        if refill is not None and refill <= now:
            used, refill = 0.0, None
        bucket = account.usage.get("resets") if account.usage else None
        raw = bucket.get("expires") if isinstance(bucket, dict) else None
        ends = sorted(
            ts for ts in map(parse_reset_ts, raw if isinstance(raw, list) else [])
            if ts is not None and now < ts <= now + HORIZON_S
        ) if _grant(account.usage, "resets", now) else []
        tanks.append(_Tank(account.number, used, refill, ends, account.is_active))
    if not tanks:
        return None

    def play(rate: float) -> tuple[float, dict[str, float], float]:
        """``(budget, waste of the better choice, what staying costs)``."""
        budget, moved = _simulate(tanks, rate, now, threshold, stay=False)
        _, stayed = _simulate(tanks, rate, now, threshold, stay=True)
        cost = sum(stayed.values()) - sum(moved.values())
        return budget, stayed if cost < STAY_COST_PTS else moved, cost

    budget, lost, stay_cost = play(pct_per_s)
    if budget <= 0:
        return None

    def share(rate: float) -> float:
        return 100.0 * sum(play(rate)[1].values()) / budget

    # SCANNED, NOT BISECTED: the engine finishes an account before leaving it,
    # so a slightly faster week can land worse and waste is not monotone. From
    # the measured speed, walk to the nearest one on the other side of the line.
    factor: float | None = 1.0
    if share(pct_per_s) > NEGLIGIBLE_PCT:
        while factor is not None and share(pct_per_s * factor) > NEGLIGIBLE_PCT:
            factor = factor * _STRIDE if factor < _FASTEST else None
    else:
        while factor > 1 / _FASTEST and (
            share(pct_per_s * factor / _STRIDE) <= NEGLIGIBLE_PCT
        ):
            factor /= _STRIDE
    if factor is not None and factor > 1.0:
        # Whether to stay is asked AT THE SPEED BEING ADVISED: too slow to save
        # everything anyway, the order stops mattering and staying looks free.
        stay_cost = play(pct_per_s * factor)[2]
    return Projection(
        wasted=sum(lost.values()), budget=budget, by_account=lost, factor=factor,
        stay_cost=stay_cost,
    )
