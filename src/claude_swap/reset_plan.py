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
#: it) waiting would leave the reset nothing worth refilling.
WAIT_ROOM_S = 12 * 3600.0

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
class Pace:
    """Whether the current speed can use every expiring reset, in tanks."""

    can_burn: float
    needed: float
    by_ts: float

    @property
    def enough(self) -> bool:
        return self.can_burn >= self.needed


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

    last_call = False
    horizon = refill + _WEEK_S if refill is not None else now + _WEEK_S
    if expires is None or expires >= horizon:
        kind = KEEP  # a whole further week starts and ends before it expires
    elif refill is not None and refill < expires and (
        expires - refill >= min(WAIT_ROOM_S, refill - now)
    ):
        kind = WAIT
    elif used >= SPENT_PCT:
        kind = PRESS
    elif used > 0 and expires - now <= LAST_CALL_S:
        kind, last_call = PRESS, True
    else:
        kind = BURN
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


def pace(
    plan: ResetPlan, pct_per_s: float | None, now: float, *, threshold: float
) -> Pace | None:
    """Can this speed empty every account whose reset is about to expire?

    Checked at each expiry in turn, and the first one that cannot be met is
    the one reported; when all can, the last. ``None`` without a measured rate
    or without anything to burn — an idle minute projects nothing.
    """
    if not pct_per_s or pct_per_s <= 0:
        return None
    needs = sorted(
        (
            item.expires_ts,
            threshold if item.kind == WAIT else max(0.0, threshold - item.used_pct),
        )
        for item in plan.advice
        if item.kind in (BURN, WAIT) and item.window == "7d" and item.expires_ts
    )
    result: Pace | None = None
    needed = 0.0
    for index, (expires, amount) in enumerate(needs):
        needed += amount
        if index + 1 < len(needs) and needs[index + 1][0] == expires:
            continue
        result = Pace(
            can_burn=pct_per_s * (expires - now) / 100.0,
            needed=needed / 100.0,
            by_ts=expires,
        )
        if not result.enough:
            break
    return result
