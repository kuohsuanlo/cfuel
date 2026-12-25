"""Which session names are one line of work.

A long-running job outlives any one session: it is branched, renamed, retyped
with a slip, continued under "you are the previous X, carry on". Counted by
raw name, its cost is scattered over all of those.

Evidence first, resemblance second. Claude Code records every title a session
has had and the session it was branched from, so most of the joining is read,
not guessed. Names are only compared when the work was on the same repos.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from difflib import SequenceMatcher

#: What Claude Code adds to a title by itself. A title WITHOUT it was chosen by
#: a person; one with it is a copy, often of somebody's opening sentence.
_COPY = re.compile(r" \((?:Branch(?: \d+)?|\d+)\)$")
_MAX_NAME = 60
#: Where work with nothing to go on is put. Sharing it means nothing.
UNASSIGNED = "(unassigned)"
_SAME_WORK = 0.5
#: A word in this many names says nothing about which job it is.
_COMMON_WORD = 3


def shown(title: str) -> str:
    """The name a title is logged under."""
    return _COPY.sub("", title)[:_MAX_NAME]


def group_names(
    sessions: dict[str, dict], rows: Iterable[dict],
    previous: dict[str, str] | None = None,
) -> dict[str, str]:
    """``{logged name: the name it counts under}``, only where they differ.

    ``sessions`` is the log's own record: ``id -> {"names": every title in
    order, "parent": id or None, "repos": {repo: USD}}``. ``previous`` is the
    last answer, kept for names whose transcripts are gone.
    """
    work: dict[str, Counter] = defaultdict(Counter)
    days: dict[str, set[str]] = defaultdict(set)
    cost: Counter = Counter()
    for row in rows:
        cost[row["session"]] += row["usd"]
        days[row["session"]].add(row["day"])
        if row["repo"] != UNASSIGNED:
            work[row["session"]][row["repo"]] += row["usd"]

    titles = {sid: entry.get("names") or [] for sid, entry in sessions.items()}
    seen = {shown(t) for names in titles.values() for t in names}
    seen |= {sid[:8] for sid in sessions}
    chosen = {
        shown(t) for names in titles.values() for t in names if not _COPY.search(t)
    }
    chosen |= {name for name in cost if name not in seen and _looks_chosen(name)}
    last = {
        sid: next((shown(t) for t in reversed(names) if shown(t) in chosen), None)
        for sid, names in titles.items()
    }
    ends = {name for name in last.values() if name} | (chosen - seen)

    # 1. What a session was called before, or what it was branched from.
    votes: dict[str, Counter] = defaultdict(Counter)
    for sid, entry in sessions.items():
        end = last[sid] or _ancestor(sid, sessions, last)
        if end:
            weight = 1 + sum((entry.get("repos") or {}).values())
            for name in {sid[:8], *map(shown, titles[sid])} - ends:
                votes[name][end] += weight
    joined = {name: tally.most_common(1)[0][0] for name, tally in votes.items()}
    for name, group in (previous or {}).items():
        if name not in seen and group in ends:
            joined[name] = group
            ends.discard(name)

    # 2. The same name, written differently.
    root = {name: name for name in ends}

    def find(name: str) -> str:
        while root[name] != name:
            name = root[name]
        return name

    words = Counter(word for name in ends for word in set(_words(name)))
    common = {word for word, count in words.items() if count > _COMMON_WORD}
    for a in sorted(ends):
        for b in sorted(ends):
            if a < b and _alike(a, b, common, _overlap(work[a], work[b])):
                a_root, b_root = find(a), find(b)
                # The general name over the special one, then the dearer.
                keep, drop = sorted((a_root, b_root), key=lambda name: (
                    len(_words(name)), -cost[name], name
                ))
                root[drop] = keep
    joined = {name: find(end) for name, end in joined.items()}
    joined.update({name: find(name) for name in ends})

    # 3. A sentence nobody ever named, and nothing recorded: the best guess.
    groups: dict[str, Counter] = defaultdict(Counter)
    active: dict[str, set[str]] = defaultdict(set)
    for name in cost.keys() & joined.keys():
        groups[joined[name]].update(work[name])
        active[joined[name]] |= days[name]
    for name in cost.keys() - joined.keys():
        joined[name] = (
            _mentioned(name, groups) or _nearest(work[name], days[name], groups, active)
            or name
        )
    return {
        name: joined[name] for name in sorted(cost) if joined[name] != name
    }


def _looks_chosen(name: str) -> bool:
    return not re.search(r"[\s/|:]", name) and not re.fullmatch(r"[0-9a-f]{8}", name)


def _ancestor(sid: str, sessions: dict, last: dict) -> str | None:
    walked = {sid}
    while (sid := sessions.get(sid, {}).get("parent")) and sid not in walked:
        if last.get(sid):
            return last[sid]
        walked.add(sid)
    return None


def _words(name: str) -> list[str]:
    return re.findall(r"[^\W_]+", name.casefold())


def _key(name: str) -> str:
    return re.sub(r"(?<=.)(?:plugin|reloaded)$", "", "".join(_words(name)))


def _overlap(a: Counter, b: Counter) -> float:
    """How alike two mixes of repos are: 0 nothing shared, 1 the same mix."""
    size = math.hypot(*a.values()) * math.hypot(*b.values())
    return sum(a[repo] * b[repo] for repo in a.keys() & b.keys()) / size if size else 0.0


def _alike(a: str, b: str, common: set[str], same_work: float) -> bool:
    key_a, key_b = sorted((_key(a), _key(b)), key=len)
    if key_a == key_b:
        return True
    if same_work < _SAME_WORK or not (_words(a) and _words(b)):
        return False
    if len(key_a) >= 8 and re.sub(r"\D", "", key_a) == re.sub(r"\D", "", key_b):
        if SequenceMatcher(None, key_a, key_b).ratio() >= 0.9:
            return True  # a slip of the keyboard
    *head_a, tail_a = _words(a)
    *head_b, tail_b = _words(b)
    short, long = sorted((tail_a, tail_b), key=len)
    if head_a and head_a == head_b and len(short) >= 4 and long.startswith(short):
        return True  # `kenshi-entity-mech` for `kenshi-entity-mechanism`
    fewer, more = sorted((set(_words(a)), set(_words(b))), key=len)
    return fewer < more and not fewer <= common


def _mentioned(name: str, groups: Iterable[str]) -> str | None:
    text = "".join(_words(name))
    named = [group for group in groups if len(_key(group)) >= 4 and _key(group) in text]
    return max(named, key=lambda group: len(_key(group)), default=None)


def _nearest(repos: Counter, days: set[str], groups: dict, active: dict) -> str | None:
    """The group doing the most similar work, preferably on the same days."""
    scored = [
        (_overlap(repos, mix) + 0.2 * len(days & active[group]) / len(days), group)
        for group, mix in groups.items() if _overlap(repos, mix) >= _SAME_WORK
    ]
    return max(scored)[1] if scored else None
