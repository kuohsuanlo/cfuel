"""API list prices, and what a request cost at the price of its own day.

USD per million tokens. Source: the platform pricing page, re-read on
``PRICE_DATE``. CACHE READ IS A COLUMN, NOT A MULTIPLIER: it is a tenth of
input on most models, a twentieth or a fortieth on others, and cache reads are
nearly all of the tokens, so a shared factor would misprice everything.
"""

from __future__ import annotations

PRICE_DATE = "2026-12-22"

#: Haiku 5.5 charges five times as much for a whole request once its prompt
#: passes 100k tokens, so those requests are tallied as a model of their own.
LONG_PROMPT_TOKENS = 100_000
LONG_PROMPT_MODEL = "claude-haiku-5-5"
LONG_PROMPT_SUFFIX = " >100k"

#: ``(input, output, cache read)``.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-fable-5-2": (8.0, 40.0, 0.2),
    "claude-mythos-5-2": (8.0, 40.0, 0.2),
    "claude-fable-5-1": (10.0, 50.0, 0.25),
    "claude-mythos-5-1": (10.0, 50.0, 0.25),
    "claude-fable-5": (10.0, 50.0, 1.0),
    "claude-mythos-5": (10.0, 50.0, 1.0),
    "claude-opus-5-6": (4.0, 20.0, 0.2),
    "claude-opus-5-5": (4.0, 20.0, 0.2),
    "claude-opus-5": (5.0, 25.0, 0.5),
    "claude-opus-4-8": (5.0, 25.0, 0.5),
    "claude-opus-4-7": (5.0, 25.0, 0.5),
    "claude-opus-4-6": (5.0, 25.0, 0.5),
    "claude-opus-4-5": (5.0, 25.0, 0.5),
    "claude-sonnet-5-6": (2.0, 10.0, 0.1),
    "claude-sonnet-5-5": (2.0, 10.0, 0.1),
    "claude-sonnet-5": (2.0, 10.0, 0.2),
    "claude-sonnet-4-6": (3.0, 15.0, 0.3),
    "claude-sonnet-4-5": (3.0, 15.0, 0.3),
    "claude-haiku-5-5 >100k": (0.5, 2.5, 0.05),
    "claude-haiku-5-5": (0.1, 0.5, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 0.1),
}

#: ``model -> (first day of the current price, the price before it)``. When a
#: price in ``PRICES`` changes, the old one moves here.
EARLIER: dict[str, tuple[str, tuple[float, float, float]]] = {
    "claude-sonnet-5-5": ("2026-10-07", (2.0, 10.0, 0.2)),
}

#: Cache writes, as a multiple of the input price.
WRITE_5M = 1.25
WRITE_1H = 2.0


def rates_for(model: str, day: str | None = None) -> tuple[float, ...] | None:
    """Rates for a transcript's model id on ``day``; None if it has no price.

    LONGEST prefix match: a transcript records ``claude-haiku-4-5-20251001``
    where the table is keyed by family, but ``claude-fable-5-1`` also starts
    with ``claude-fable-5``, and a point release has its own price.
    """
    best = max((name for name in PRICES if model.startswith(name)),
               key=len, default=None)
    if best is None:
        return None
    changed = EARLIER.get(best)
    if changed is not None and day is not None and day < changed[0]:
        return changed[1]
    return PRICES[best]


def cost(counts, rates: tuple[float, ...] | None) -> float:
    """USD for ``(input, output, cache read, 5m write, 1h write)`` tokens."""
    if rates is None:
        return 0.0
    inp, out, read, write_5m, write_1h = counts
    return (
        inp * rates[0] + out * rates[1] + read * rates[2]
        + write_5m * rates[0] * WRITE_5M + write_1h * rates[0] * WRITE_1H
    ) / 1_000_000.0


def model_label(model: str) -> str:
    """``claude-fable-5`` -> ``Fable 5``. The name a person uses."""
    name, _, suffix = model.partition(" ")
    stem = name.split("[", 1)[0].removeprefix("claude-")
    parts = [p for p in stem.split("-") if not p.isdigit() or len(p) < 5]
    if not parts:
        return model
    label = " ".join([parts[0].capitalize(), ".".join(parts[1:3])]).strip()
    return f"{label} {suffix}".strip()
