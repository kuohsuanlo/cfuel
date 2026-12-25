"""The usage log: what was spent, per day, repo, session and model.

Claude Code's transcripts are the only record of what a request used, and they
are enormous because they hold the conversations. This keeps the few numbers
that matter in a folder of small text files, one per day, under git::

    usage-log/
      days/2026/12/22.jsonl   one line per repo + session + model + version
      ids/2026/12/22.bin      8-byte hash of each request already counted
      session-groups.json     session names that count as one (session_groups)

A line carries the price it was costed at, so a later price change never
rewrites the past. Once a transcript has been read into the log it can be
deleted without losing a cent of the history.

EACH REQUEST COUNTS ONCE. Claude Code writes one line per content block, all
repeating the request's usage, and a branched session starts with a copy of its
parent; summing lines over-counted a long chat three times. The ids make a
re-read harmless too, even with the reading positions lost.

WHICH REPO is read off the work itself: the paths in a request's tool calls,
resolved to the git checkout that holds them. A folder Claude is started in is
a project too, git or not, unless it is just where the checkouts are kept. A
request that names no path belongs to the repo worked on around it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from claude_swap import pricing
from claude_swap.locking import FileLock
from claude_swap.paths import get_backup_root, get_claude_config_home
from claude_swap.session_groups import UNASSIGNED, group_names, shown

ID_BYTES = 8
_GROUPS = "session-groups.json"
_COUNTS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
#: Bytes unread before a sweep is worth several processes.
_PARALLEL_BYTES = 1_000_000_000
_FLUSH_S = 20.0
_EDIT_TOOLS = frozenset({"Edit", "Write", "NotebookEdit"})
_EDIT_WEIGHT = 5
#: How long subagent transcripts and tool output are left alone by default.
KEEP_DAYS = 7
_BRANCH = re.compile(r" \(Branch(?: \d+)?\)$")
_PARENT = re.compile(rb'"forkedFrom":\s*\{"sessionId":\s*"([0-9a-f-]{36})"')

#: ``(id, day, model, version, repo or None, five token counts)``.
Record = tuple[bytes, str, str, str, "str | None", tuple[int, ...]]
#: ``(repo, session, model, version, is subagent)``.
Key = tuple[str, str, str, str, bool]


# -- which repo ------------------------------------------------------------


class RepoFinder:
    """Path -> ``owner/repo``, by the git checkout that holds it."""

    def __init__(self, home: Path | None = None) -> None:
        self.home = str(home or Path.home())
        try:
            self._started_in = set(os.listdir(get_claude_config_home() / "projects"))
        except OSError:
            self._started_in = set()
        self._chains: dict[str, tuple[tuple[str, str], ...]] = {}
        self._paths = re.compile(
            r"(?:~|\$HOME|\$\{HOME\}|" + re.escape(self.home) + r")(/[\w.@+/-]+)",
            re.ASCII,
        )

    def in_text(self, text: str) -> Iterator[str]:
        """Repos of every path under the home folder mentioned in ``text``."""
        for tail in self._paths.findall(text):
            repo = self.of(self.home + tail)
            if repo:
                yield repo

    def of(self, path: str) -> str | None:
        chain = self._chain(os.path.normpath(path))
        named = [name for _, name in chain if name]
        if not named:
            return f"(no GitHub) {os.path.basename(chain[-1][0])}" if chain else None
        # A checkout of somebody else's code kept inside your own repo is work
        # on YOUR repo; one of your own nested in another is its own project.
        inner, outer = named[0], named[-1]
        return inner if inner.split("/")[0] == outer.split("/")[0] else outer

    def _chain(self, path: str) -> tuple[tuple[str, str], ...]:
        """``(folder, remote name)`` of each enclosing checkout, inner first."""
        if len(path) <= len(self.home) or not path.startswith(self.home + os.sep):
            return ()
        known = self._chains.get(path)
        if known is None:
            known = self._chain(os.path.dirname(path))
            git = os.path.join(path, ".git")
            if os.path.exists(git):
                known = ((path, self._remote(git)), *known)
            elif not known and self._is_project(path):
                known = ((path, ""),)
            self._chains[path] = known
        return known

    def _is_project(self, path: str) -> bool:
        """Whether Claude is started right here, and not to reach the repos in it."""
        if re.sub(r"[^A-Za-z0-9]", "-", path) not in self._started_in:
            return False
        try:
            with os.scandir(path) as inside:
                return not any(
                    os.path.exists(os.path.join(item.path, ".git")) for item in inside
                )
        except OSError:
            return False

    @staticmethod
    def _remote(git: str) -> str:
        try:
            if os.path.isfile(git):  # a worktree or submodule points elsewhere
                target = Path(git).read_text(errors="replace").partition("gitdir:")[2]
                git = os.path.normpath(
                    os.path.join(os.path.dirname(git), target.strip())
                ).split(f"{os.sep}worktrees{os.sep}")[0]
            config = Path(git, "config").read_text(errors="replace")
        except OSError:
            return ""
        match = re.search(
            r'\[remote "origin"\][^\[]*?\burl\s*=\s*(\S+)', config
        ) or re.search(r"\burl\s*=\s*(\S+)", config)
        remote = re.match(
            r"(?:\w+://)?(?:[^/@]+@)?[\w.-]+[:/](?:\d+/)?([\w.-]+/[\w.-]+?)(?:\.git)?/?$",
            match.group(1),
        ) if match and not match.group(1).startswith(("/", ".", "file:")) else None
        return remote.group(1) if remote else ""


# -- reading transcripts ---------------------------------------------------


@dataclass
class _File:
    path: str
    session: str  # the main transcript's id, for a subagent too
    agent: bool
    size: int
    at: int = 0
    repo: str | None = None


@dataclass
class _Read:
    file: _File
    records: list[Record] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)
    parent: str | None = None  # the session this one was branched from


def _day_of(stamp: object) -> str:
    try:
        return datetime.fromisoformat(
            str(stamp).replace("Z", "+00:00")
        ).astimezone().strftime("%Y-%m-%d")
    except ValueError:
        return "1970-01-01"


_finder: RepoFinder | None = None


def _read_file(file: _File) -> _Read:
    """Everything appended to one transcript since ``file.at``."""
    global _finder
    if _finder is None or _finder.home != str(Path.home()):
        _finder = RepoFinder()
    out = _Read(file)
    found: dict[bytes, list] = {}
    votes: dict[bytes, Counter] = {}
    try:
        with open(file.path, "rb") as handle:
            handle.seek(file.at)
            for raw in handle:
                if not raw.endswith(b"\n"):
                    break  # still being written; next time starts from here
                file.at += len(raw)
                if out.parent is None and not file.agent and b'"forkedFrom"' in raw:
                    match = _PARENT.search(raw)
                    out.parent = match.group(1).decode() if match else None
                if b'"custom-title"' in raw and not file.agent:
                    title = _title(raw)
                    if title and title not in out.titles[-1:]:
                        out.titles.append(title)
                elif b'"usage"' in raw and b'"assistant"' in raw:
                    _read_request(raw, found, votes, _finder)
    except OSError:
        return out
    tagged = [
        votes[key].most_common(1)[0][0] if votes.get(key) else None for key in found
    ]
    # No path named: the repo worked on before it, or for an opening stretch
    # the first one after it.
    repo = file.repo or next((tag for tag in tagged if tag), None)
    for (key, (day, model, version, counts)), tag in zip(found.items(), tagged):
        repo = tag or repo
        out.records.append((key, day, model, version, repo, counts))
    file.repo = repo
    return out


def _title(raw: bytes) -> str | None:
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("type") != "custom-title":
        return None
    title = record.get("customTitle")
    return " ".join(title.split()) if isinstance(title, str) else None


def _read_request(raw: bytes, found: dict, votes: dict, repos: RepoFinder) -> None:
    try:
        record = json.loads(raw)
    except ValueError:
        return
    if not isinstance(record, dict) or record.get("type") != "assistant":
        return
    message = record.get("message") or {}
    usage, model = message.get("usage"), message.get("model")
    if (
        not isinstance(usage, dict) or not isinstance(model, str)
        or model.startswith("<")
    ):
        return
    name = message.get("id") or record.get("uuid")
    seed = name.encode() if isinstance(name, str) else raw
    key = hashlib.blake2b(seed, digest_size=ID_BYTES).digest()

    tally = votes.setdefault(key, Counter())
    for block in message.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        given = block.get("input") or {}
        if block.get("name") in _EDIT_TOOLS and isinstance(given, dict):
            text = str(given.get("file_path") or given.get("notebook_path") or "")
            weight = _EDIT_WEIGHT  # changing a file says more than naming one
        else:
            text, weight = json.dumps(given, ensure_ascii=False)[:20_000], 1
        for repo in repos.in_text(text):
            tally[repo] += weight
    cwd = record.get("cwd")
    here = repos.of(cwd) if isinstance(cwd, str) else None
    if here:
        tally[here] += 1

    def count(field_name: str, source: dict = usage) -> int:
        value = source.get(field_name)
        return int(value) if isinstance(value, (int, float)) else 0

    writes = count("cache_creation_input_tokens")
    split = usage.get("cache_creation")
    hour = min(writes, count("ephemeral_1h_input_tokens", split)) if isinstance(
        split, dict
    ) else 0
    counts = (
        count("input_tokens"), count("output_tokens"),
        count("cache_read_input_tokens"), writes - hour, hour,
    )
    if not any(counts):
        return
    if model.startswith(pricing.LONG_PROMPT_MODEL) and (
        sum(counts) - counts[1] > pricing.LONG_PROMPT_TOKENS
    ):
        model = pricing.LONG_PROMPT_MODEL + pricing.LONG_PROMPT_SUFFIX
    known = found.get(key)
    if known is None or counts[1] > known[3][1]:
        found[key] = [
            _day_of(record.get("timestamp")), model,
            str(record.get("version") or "?"), counts,
        ]


# -- the log ---------------------------------------------------------------


class UsageLedger:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._days: dict[str, dict[Key, list]] = {}
        self._ids: dict[str, set[bytes]] = {}
        self._dirty: set[str] = set()
        self._files: dict[str, list] = {}
        self._sessions: dict[str, dict] = {}

    # files ----------------------------------------------------------------

    def _day_path(self, day: str, kind: str = "days") -> Path:
        year, month, date = day.split("-")
        suffix = "jsonl" if kind == "days" else "bin"
        return self.root / kind / year / month / f"{date}.{suffix}"

    def _load_day(self, day: str) -> None:
        if day in self._days:
            return
        rows: dict[Key, list] = {}
        for row in _read_rows(self._day_path(day)):
            row["day"] = day
            _reprice(row)
            rows[_key(row)] = [
                row["requests"], [row[name] for name in _COUNTS],
                row["usd_per_mtok"], row["usd"],
            ]
        try:
            packed = self._day_path(day, "ids").read_bytes()
        except OSError:
            packed = b""
        self._days[day] = rows
        self._ids[day] = {
            packed[i:i + ID_BYTES] for i in range(0, len(packed), ID_BYTES)
        }

    def _flush(self) -> None:
        for day in sorted(self._dirty):
            lines = [
                json.dumps({
                    "repo": repo, "session": session, "model": model,
                    "version": version, "agent": agent, "requests": requests,
                    **dict(zip(_COUNTS, counts)),
                    "usd_per_mtok": rates, "usd": round(usd, 6),
                    **({} if pricing.is_known(model) else {"estimate": True}),
                }, ensure_ascii=False)
                for (repo, session, model, version, agent),
                    (requests, counts, rates, usd)
                in sorted(self._days[day].items())
            ]
            _replace(self._day_path(day), ("\n".join(lines) + "\n").encode())
            _replace(self._day_path(day, "ids"), b"".join(sorted(self._ids[day])))
        self._dirty.clear()
        _replace(self.root / ".state.json", json.dumps({
            "version": 1, "files": self._files, "sessions": self._sessions,
        }, ensure_ascii=False).encode())

    def _load_state(self) -> None:
        try:
            state = json.loads((self.root / ".state.json").read_text("utf-8"))
            if state["version"] == 1:
                self._files, self._sessions = state["files"], state["sessions"]
        except (OSError, ValueError, KeyError, TypeError):
            pass  # a full re-read; the ids keep it from counting twice

    # counting -------------------------------------------------------------

    def _book(self, record: Record, repo: str, session: str, agent: bool) -> float:
        key, day, model, version, _, counts = record
        self._load_day(day)
        if key in self._ids[day]:
            return 0.0
        self._ids[day].add(key)
        self._dirty.add(day)
        rates = pricing.rates_for(model, day)
        row = self._days[day].setdefault(
            (repo, session, model, version, agent),
            [0, [0] * len(_COUNTS), list(rates) if rates else None, 0.0],
        )
        usd = pricing.cost(counts, rates)
        row[0] += 1
        row[1] = [have + new for have, new in zip(row[1], counts)]
        row[3] += usd
        return usd

    def sweep(
        self,
        projects: Iterable[Path],
        *,
        jobs: int | None = None,
        on_progress: Callable[[float], None] | None = None,
    ) -> bool:
        """Read what was appended since last time. False if one is running."""
        self.root.mkdir(parents=True, exist_ok=True)
        lock = FileLock(self.root / ".lock", timeout=0.0)
        if not lock.acquire():
            return False
        try:
            self._sweep(list(projects), jobs, on_progress)
        finally:
            lock.release()
        return True

    def _sweep(self, projects, jobs, on_progress) -> None:
        self._load_state()
        files = list(_transcripts(projects))
        present = {file.path for file in files}
        self._files = {p: row for p, row in self._files.items() if p in present}
        pending = []
        for file in files:
            at, repo = self._files.get(file.path, (0, None))
            if file.size < at:
                at, repo = 0, None  # rewritten: the position means nothing now
            if not file.agent and "names" not in self._sessions.get(file.session, {}):
                at, repo = 0, None  # read before titles were kept; costs are safe
            file.at, file.repo = at, repo
            if file.size > at:
                pending.append(file)
        backlog = sum(file.size - file.at for file in pending) or 1
        if jobs is None:
            jobs = min(5, max(1, (os.cpu_count() or 2) // 4)) if (
                backlog > _PARALLEL_BYTES
            ) else 1
        done = 0
        orphans: list[tuple[Record, _File]] = []
        flushed = time.monotonic()

        def take(read: _Read) -> None:
            entry = self._sessions.setdefault(
                read.file.session, {"title": None, "repos": {}}
            )
            title = shown(entry["title"] or read.file.session[:8])
            for record in read.records:
                if record[4] is None:
                    orphans.append((record, read.file))
                    continue
                usd = self._book(record, record[4], title, read.file.agent)
                if usd:
                    repos = entry["repos"]
                    repos[record[4]] = round(repos.get(record[4], 0.0) + usd, 6)
            self._files[read.file.path] = [read.file.at, read.file.repo]

        def settle() -> None:
            """Nothing in the file named a repo: the session's main one."""
            for record, file in orphans:
                entry = self._sessions[file.session]
                repo = max(
                    entry["repos"], key=entry["repos"].get, default=UNASSIGNED
                )
                title = shown(entry["title"] or file.session[:8])
                self._book(record, repo, title, file.agent)
            orphans.clear()

        def progress(read: _Read, start: int) -> None:
            nonlocal done
            done += read.file.size - start
            if on_progress is not None:
                on_progress(min(1.0, done / backlog))

        starts = {file.path: file.at for file in pending}
        # Main transcripts first: they name the session its subagents ran in.
        mains = []
        for read in _read_all([f for f in pending if not f.agent], jobs):
            entry = self._sessions.setdefault(
                read.file.session, {"title": None, "repos": {}}
            )
            names = entry.setdefault("names", [])
            names.extend(t for t in read.titles if t not in names[-1:])
            entry["title"] = names[-1] if names else entry["title"]
            entry["parent"] = entry.get("parent") or read.parent
            mains.append(read)
            progress(read, starts[read.file.path])
        # A branch opens with a copy of its parent, whose cost it is not.
        mains.sort(key=lambda read: bool(
            _BRANCH.search(self._sessions[read.file.session]["title"] or "")
        ))
        for read in mains:
            take(read)
        for read in _read_all([f for f in pending if f.agent], jobs):
            take(read)
            progress(read, starts[read.file.path])
            if time.monotonic() - flushed > _FLUSH_S:
                settle()
                self._flush()
                flushed = time.monotonic()
        settle()
        if pending:
            self._flush()

    def group_sessions(self) -> None:
        """Work out again which session names are one line of work."""
        self._load_state()
        before = load_groups(self.root)
        groups = group_names(self._sessions, load_rows(self.root, {}), before)
        if groups != before:
            _replace(self.root / _GROUPS, json.dumps(
                groups, ensure_ascii=False, indent=1
            ).encode())

    # git ------------------------------------------------------------------

    def commit(self, message: str, *, force: bool = False) -> bool:
        """Record the log in its own git history, at most daily unless forced."""
        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(self.root), "-c", "user.name=cfuel",
                 "-c", "user.email=cfuel@localhost", "-c", "commit.gpgsign=false",
                 *args],
                capture_output=True, text=True, timeout=120, check=True,
            ).stdout.strip()

        try:
            if not (self.root / ".git").exists():
                git("init", "-q")
                (self.root / ".gitignore").write_text(".state.json\n.lock\n*.tmp\n")
            elif not force:
                last = git("log", "-1", "--format=%cd", "--date=format:%Y-%m-%d")
                if last == time.strftime("%Y-%m-%d"):
                    return False
            git("add", "-A")
            if not git("status", "--porcelain"):
                return False
            git("commit", "-q", "-m", message)
            return True
        except (OSError, subprocess.SubprocessError):
            return False  # no git: the files are the record, history is a bonus

    # clearing -------------------------------------------------------------

    def prunable(
        self, projects: Iterable[Path], older_than_s: float
    ) -> list[tuple[Path, int]]:
        """Subagent transcripts and saved tool output nobody touched lately.

        Never a main transcript, which is what ``--resume`` reads; never a
        workflow's ``journal.jsonl``, which is what resumes a workflow; and
        never a transcript the log has not read to its last byte.
        """
        self._load_state()
        cutoff = time.time() - older_than_s
        out = []
        for project in projects:
            for folder, _, names in os.walk(project):
                parts = Path(folder).relative_to(project).parts
                saved = "tool-results" in parts[2:3]
                if not saved and "subagents" not in parts[2:3]:
                    continue
                for name in names:
                    path = Path(folder, name)
                    if not path.match("*.txt" if saved else "agent-*.jsonl"):
                        continue
                    try:
                        if path.is_symlink():
                            continue
                        stat = path.stat()
                    except OSError:
                        continue
                    if stat.st_mtime >= cutoff:
                        continue
                    if not saved and (
                        self._files.get(str(path), (0,))[0] != stat.st_size
                    ):
                        continue
                    out.append((path, stat.st_size))
        return out

    def clear(self, found: list[tuple[Path, int]]) -> tuple[int, int]:
        """Delete what ``prunable`` found; returns ``(files, bytes)`` gone."""
        self.commit("usage before clearing transcripts", force=True)
        gone = freed = 0
        for path, size in found:
            try:
                path.unlink()
            except OSError:
                continue
            gone, freed = gone + 1, freed + size
        return gone, freed


def disk_use(projects: Iterable[Path]) -> dict[str, int]:
    """Bytes of Claude Code's own logs: ``chats``, ``subagents``, ``tools``."""
    use = {"chats": 0, "subagents": 0, "tools": 0}
    for project in projects:
        for folder, _, names in os.walk(project):
            parts = Path(folder).relative_to(project).parts
            kind = {"subagents": "subagents", "tool-results": "tools"}.get(
                parts[2] if len(parts) > 2 else "", "chats"
            )
            for name in names:
                try:
                    use[kind] += os.lstat(os.path.join(folder, name)).st_size
                except OSError:
                    continue
    return use


def _read_all(files: list[_File], jobs: int) -> Iterator[_Read]:
    files = sorted(files, key=lambda file: file.at - file.size)
    if jobs <= 1 or len(files) < 2:
        yield from map(_read_file, files)
        return
    with ProcessPoolExecutor(jobs) as pool:
        waiting = {pool.submit(_read_file, file) for file in files}
        for future in as_completed(waiting):
            waiting.discard(future)
            yield future.result()


def _transcripts(projects: Iterable[Path]) -> Iterator[_File]:
    for project_root in projects:
        for folder, subfolders, names in os.walk(project_root):
            if "tool-results" in subfolders:
                subfolders.remove("tool-results")
            parts = Path(folder).relative_to(project_root).parts
            if not parts:
                continue
            for name in names:
                if not name.endswith(".jsonl"):
                    continue
                path = os.path.join(folder, name)
                try:
                    size = os.stat(path).st_size
                except OSError:
                    continue
                agent = len(parts) > 1
                yield _File(path, parts[1] if agent else name[:-6], agent, size)


def _key(row: dict) -> Key:
    return (row["repo"], row["session"], row["model"], row["version"], row["agent"])


def _read_rows(path: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    except OSError:
        return []


def _reprice(row: dict) -> dict:
    """Replace a price guessed from a neighbouring version, once it is known."""
    if row.get("estimate") and pricing.is_known(row["model"]):
        rates = pricing.rates_for(row["model"], row.get("day"))
        row["usd_per_mtok"] = list(rates)
        row["usd"] = pricing.cost([row[name] for name in _COUNTS], rates)
        del row["estimate"]
    return row


def _replace(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    scratch.write_bytes(data)
    os.replace(scratch, path)


# -- reading the log back --------------------------------------------------


def load_groups(root: Path) -> dict[str, str]:
    """``{session name: the name it counts under}``, where they differ."""
    try:
        return json.loads((root / _GROUPS).read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def load_rows(root: Path, groups: dict[str, str] | None = None) -> list[dict]:
    """Every line of the log, with its ``day``, total ``tokens`` and ``usd_now``.

    ``usd`` is the price of the day. ``usd_now`` is the same tokens on the
    newest model of the same family, at today's price. ``session`` is the line of
    work it counts under, ``session_name`` what it was called at the time.
    """
    groups = load_groups(root) if groups is None else groups
    rows = []
    for path in sorted((root / "days").glob("*/*/*.jsonl")):
        day = f"{path.parent.parent.name}-{path.parent.name}-{path.stem}"
        for row in _read_rows(path):
            row["day"] = day
            row["session_name"] = row["session"]
            row["session"] = groups.get(row["session"], row["session"])
            _reprice(row)
            counts = [row[name] for name in _COUNTS]
            row["tokens"] = sum(counts)
            newest = pricing.successor(row["model"])
            row["usd_now"] = pricing.cost(
                counts, pricing.PRICES[newest] if newest else None
            )
            rows.append(row)
    return rows


def ranked(rows: Iterable[dict], field_name: str) -> list[tuple[str, float, int, int]]:
    """``(name, USD, tokens, requests)`` per value of a field, dearest first."""
    out: dict[str, list] = {}
    for row in rows:
        name = row["day"][:7] if field_name == "month" else row[field_name]
        total = out.setdefault(name, [0.0, 0, 0])
        total[0] += row["usd"]
        total[1] += row["tokens"]
        total[2] += row["requests"]
    return sorted(
        ((name, *total) for name, total in out.items()),
        key=lambda item: (-item[1], str(item[0])),
    )


def project_roots() -> list[Path]:
    """Where transcripts live: the default login's, then each session profile's."""
    roots = [get_claude_config_home() / "projects"]
    for path in sorted((get_backup_root() / "sessions").glob("*/projects")):
        if not path.is_symlink():  # shared history is the same files again
            roots.append(path)
    return [root for root in roots if root.is_dir()]


def main(argv: list[str] | None = None) -> int:
    """One sweep, run as its own low-priority process by the screen."""
    parser = argparse.ArgumentParser(prog="claude_swap.usage_ledger")
    parser.add_argument("root", type=Path)
    args = parser.parse_args(argv)
    if hasattr(os, "nice"):
        os.nice(10)
    ledger = UsageLedger(args.root)
    if ledger.sweep(
        project_roots(), on_progress=lambda share: print(f"{share:.4f}", flush=True)
    ):
        ledger.group_sessions()
        ledger.commit(f"usage up to {time.strftime('%Y-%m-%d %H:%M')}")
        # The running totals this log replaced.
        (args.root.parent / "cache" / "lifetime.json").unlink(missing_ok=True)
    roots = project_roots()
    old = ledger.prunable(roots, KEEP_DAYS * 86400.0)
    print("disk " + json.dumps({
        **disk_use(roots),
        "old_files": len(old), "old_bytes": sum(size for _, size in old),
        "log": disk_use([args.root])["chats"],
    }), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
