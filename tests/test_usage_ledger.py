"""The usage log: each request once, at its day's price, on the right repo."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from claude_swap import pricing, usage_ledger
from claude_swap.usage_ledger import RepoFinder, UsageLedger, load_rows, ranked

NOON = "2026-12-01T04:00:00.000Z"


def checkout(folder: Path, remote: str | None) -> Path:
    git = folder / ".git"
    git.mkdir(parents=True)
    (git / "config").write_text(
        f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {remote}\n'
        if remote else "[core]\n"
    )
    return folder


def request(name, output=1_000_000, *, model="claude-opus-5-5", path=None,
            stamp=NOON, cwd=None, **usage):
    content = [{"type": "tool_use", "name": "Edit",
                "input": {"file_path": str(path)}}] if path else []
    return json.dumps({
        "type": "assistant", "timestamp": stamp, "version": "2.1.354",
        "cwd": str(cwd) if cwd else "/",
        "message": {"id": name, "model": model, "content": content,
                    "usage": {"output_tokens": output, **usage}},
    }) + "\n"


def titled(name):
    return json.dumps({"type": "custom-title", "customTitle": name}) + "\n"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A home folder with two repos, a projects folder and an empty log."""
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)

    class World:
        projects = home / ".claude" / "projects"
        log = tmp_path / "usage-log"
        game = checkout(home / "game", "git@github.com:me/game.git")
        site = checkout(home / "site", "https://github.com/me/site")

        def write(self, relative, *lines, mode="a"):
            path = self.projects / "-p" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open(mode) as handle:
                handle.write("".join(lines))
            return path

        def sweep(self):
            assert UsageLedger(self.log).sweep([self.projects])
            return load_rows(self.log)

    return World()


class TestCounting:
    def test_repeated_lines_and_branch_copies_count_once(self, world):
        first = request("m1", path=world.game / "a.py")
        world.write("aaa.jsonl", titled("game work"), first, first, first)
        world.write("bbb.jsonl", titled("game work (Branch 2)"), first,
                    request("m2", path=world.site / "b.py"))
        rows = world.sweep()
        assert sum(row["requests"] for row in rows) == 2
        assert sum(row["usd"] for row in rows) == pytest.approx(40.0)
        assert {row["session"] for row in rows} == {"game work"}

    def test_subagents_are_counted_under_their_session(self, world):
        world.write("aaa.jsonl", titled("art"), request("m1", path=world.game / "a"))
        world.write("aaa/subagents/agent-1.jsonl", request("m2"))
        world.write("aaa/subagents/workflows/wf_1/agent-2.jsonl", request("m3"))
        world.write("aaa/tool-results/x.jsonl", request("m4"))
        rows = world.sweep()
        assert ranked(rows, "agent") == [
            (True, pytest.approx(40.0), 2_000_000, 2),
            (False, pytest.approx(20.0), 1_000_000, 1),
        ]
        # Neither subagent named a path: the session's own repo.
        assert {row["repo"] for row in rows} == {"me/game"}
        assert {row["session"] for row in rows} == {"art"}

    def test_a_second_sweep_adds_only_what_is_new(self, world):
        path = world.write("aaa.jsonl", request("m1", path=world.game / "a"))
        world.sweep()
        tail = request("m2")
        world.write("aaa.jsonl", tail[:40])  # caught mid-write
        assert sum(r["requests"] for r in world.sweep()) == 1
        world.write("aaa.jsonl", tail[40:])
        rows = world.sweep()
        assert sum(r["requests"] for r in rows) == 2
        # It named no path: the repo the session was on before the sweep.
        assert {r["repo"] for r in rows} == {"me/game"}
        assert path.stat().st_size

    def test_losing_the_positions_or_the_transcripts_changes_nothing(self, world):
        path = world.write("aaa.jsonl", request("m1", path=world.game / "a"))
        before = world.sweep()
        (world.log / ".state.json").write_text("{broken")
        assert world.sweep() == before
        path.unlink()
        world.write("ccc.jsonl", request("m9", path=world.site / "b"))
        after = world.sweep()
        assert sum(row["usd"] for row in after) == pytest.approx(40.0)

    def test_noise_is_not_a_request(self, world):
        world.write(
            "aaa.jsonl", "{not json\n",
            json.dumps({"type": "user", "message": {
                "model": "claude-opus-5-5", "usage": {"output_tokens": 9},
                "note": "assistant"}}) + "\n",
            request("m1", model="<synthetic>"), request("m2", output=0),
        )
        assert world.sweep() == []

    def test_a_running_sweep_is_not_joined(self, world):
        from claude_swap.locking import FileLock

        world.log.mkdir()
        with FileLock(world.log / ".lock"):
            assert not UsageLedger(world.log).sweep([world.projects])


class TestSessions:
    def test_a_rename_after_the_fact_moves_what_was_already_logged(self, world):
        world.write("aaa.jsonl", titled("carry on (Branch)"),
                    request("m1", path=world.game / "a"))
        assert world.sweep()[0]["session"] == "carry on"
        world.write("aaa.jsonl", titled("art"), request("m2"))
        rows = world.sweep()
        assert {row["session"] for row in rows} == {"art"}
        assert {row["session_name"] for row in rows} == {"carry on", "art"}
        assert sum(row["usd"] for row in rows) == pytest.approx(40.0)
        assert load_rows(world.log, {})[0]["session"] in ("carry on", "art")

    def test_a_branch_is_traced_to_its_parent(self, world):
        parent, child = "a" * 8 + "-0000-0000-0000-" + "0" * 12, "bbbbbbbb"
        world.write(f"{parent}.jsonl", titled("art"),
                    request("m1", path=world.game / "a"))
        copied = json.loads(request("m1", path=world.game / "a"))
        copied["forkedFrom"] = {"sessionId": parent, "messageUuid": "x"}
        world.write(f"{child}.jsonl", titled("what now (Branch)"),
                    json.dumps(copied, separators=(",", ":")) + "\n", request("m2"))
        assert ranked(world.sweep(), "session") == [
            ("art", pytest.approx(40.0), 2_000_000, 2)
        ]

    def test_a_log_from_before_titles_were_kept_is_read_again_safely(self, world):
        world.write("aaa.jsonl", titled("old"), titled("new"),
                    request("m1", path=world.game / "a"))
        before = world.sweep()
        state = json.loads((world.log / ".state.json").read_text())
        for entry in state["sessions"].values():
            del entry["names"], entry["parent"]
        (world.log / ".state.json").write_text(json.dumps(state))
        assert world.sweep() == before
        state = json.loads((world.log / ".state.json").read_text())
        assert state["sessions"]["aaa"]["names"] == ["old", "new"]


class TestRepo:
    def test_the_checkout_that_holds_the_path(self, world):
        home = Path.home()
        checkout(world.game / "vendor" / "lib", "https://github.com/them/lib.git")
        checkout(world.game / "tools" / "mine", "git@github.com:me/mine.git")
        checkout(world.game / "cache", "file:///somewhere/else")
        checkout(home / "loose", None)
        tree = home / "wt" / "fix"
        tree.mkdir(parents=True)
        (tree / ".git").write_text(f"gitdir: {world.game}/.git/worktrees/fix\n")
        find = RepoFinder().of
        assert find(f"{world.game}/src/x.py") == "me/game"
        assert find(f"{world.game}/vendor/lib/x.c") == "me/game"  # not my project
        assert find(f"{world.game}/tools/mine/x.py") == "me/mine"
        assert find(f"{world.game}/cache/x") == "me/game"
        assert find(f"{tree}/src/x.py") == "me/game"
        assert find(f"{home}/loose/x") == "(no GitHub) loose"
        assert find(f"{home}/elsewhere/x") is None
        assert find("/etc/passwd") is None

    def test_requests_without_a_path_follow_their_neighbours(self, world):
        world.write(
            "aaa.jsonl", request("m1"), request("m2", path=world.site / "a"),
            request("m3"), request("m4", path=world.game / "b"), request("m5"),
        )
        assert {name: count for name, _, _, count in ranked(world.sweep(), "repo")} == {
            "me/site": 3, "me/game": 2,
        }

    def test_a_shell_command_and_the_folder_it_runs_in_both_count(self, world):
        line = json.loads(request("m1", cwd=world.site))
        line["message"]["content"] = [{
            "type": "tool_use", "name": "Bash",
            "input": {"command": "cat ~/game/a ~/game/b"},
        }]
        world.write("aaa.jsonl", json.dumps(line) + "\n",
                    request("m2", cwd=world.site))
        assert dict((r["repo"], r["requests"]) for r in world.sweep()) == {
            "me/game": 1, "me/site": 1,
        }

    def test_a_folder_claude_starts_in_is_a_project_without_git(self, world):
        home = Path.home()
        desk, ops = home / "desk", home / "desk" / "ops"
        checkout(desk / "tool", "git@github.com:me/tool.git")
        ops.mkdir()
        for folder in (desk, ops):
            name = str(folder).replace("/", "-").replace("_", "-").replace(".", "-")
            (world.projects / name).mkdir(parents=True)
        find = RepoFinder().of
        assert find(f"{ops}/reports/x.md") == "(no GitHub) ops"
        assert find(f"{desk}/tool/x.py") == "me/tool"
        assert find(f"{desk}/notes.md") is None  # only where the repos are kept

    def test_nothing_to_go_on_says_so(self, world):
        world.write("aaa.jsonl", request("m1"))
        assert world.sweep()[0]["repo"] == usage_ledger.UNASSIGNED


class TestPrice:
    def test_the_price_of_the_day(self, world):
        for name, stamp in (("m1", "2026-10-01T04:00:00Z"), ("m2", "2026-12-01T04:00:00Z")):
            world.write("aaa.jsonl", request(
                name, output=0, model="claude-sonnet-5-5", stamp=stamp,
                cache_read_input_tokens=1_000_000,
            ))
        assert [row["usd"] for row in world.sweep()] == [
            pytest.approx(0.2), pytest.approx(0.1)
        ]

    def test_a_written_day_keeps_the_price_it_was_costed_at(self, world, monkeypatch):
        world.write("aaa.jsonl", request("m1"))
        world.sweep()
        monkeypatch.setitem(pricing.PRICES, "claude-opus-5-5", (99.0, 99.0, 99.0))
        world.write("aaa.jsonl", request("m2", stamp="2026-12-02T04:00:00Z"))
        assert [round(row["usd"]) for row in world.sweep()] == [20, 99]

    def test_an_hour_long_cache_write_costs_more(self):
        rates = (4.0, 20.0, 0.2)
        assert pricing.cost((0, 0, 0, 1e6, 0), rates) == pytest.approx(5.0)
        assert pricing.cost((0, 0, 0, 0, 1e6), rates) == pytest.approx(8.0)
        assert pricing.cost((1e6, 1e6, 1e6, 0, 0), rates) == pytest.approx(24.2)

    def test_haiku_long_prompts_are_priced_apart(self, world):
        for name, read in (("m1", 90_000), ("m2", 150_000)):
            world.write("aaa.jsonl", request(
                name, output=0, model="claude-haiku-5-5", cache_read_input_tokens=read
            ))
        assert {row["model"]: row["usd"] for row in world.sweep()} == {
            "claude-haiku-5-5": pytest.approx(0.0009),
            "claude-haiku-5-5 >100k": pytest.approx(0.0075),
        }

    def test_a_version_the_table_lacks_takes_the_nearest(self, world, monkeypatch):
        assert pricing.priced_as("claude-opus-5-7") == "claude-opus-5-6"
        assert pricing.priced_as("claude-opus-3") == "claude-opus-4"
        assert not pricing.is_known("claude-opus-5-7")
        assert pricing.is_known("claude-opus-5-20260724")
        assert pricing.is_known("claude-opus-5[1m]")
        world.write("aaa.jsonl", request("m1", model="claude-opus-5-7"))
        assert world.sweep()[0]["usd"] == pytest.approx(20.0)
        # Once its own price is known, the guess is corrected, on disk too.
        monkeypatch.setitem(pricing.PRICES, "claude-opus-5-7", (3.0, 15.0, 0.1))
        assert load_rows(world.log)[0]["usd"] == pytest.approx(15.0)
        world.write("aaa.jsonl", request("m2", model="claude-opus-5-7"))
        (row,) = world.sweep()
        assert row["usd"] == pytest.approx(30.0) and "estimate" not in row

    def test_today_is_the_newest_model_of_the_family(self, world):
        world.write("aaa.jsonl", request("m1", model="claude-opus-5"),
                    request("m2", model="claude-haiku-4-5-20251001"))
        rows = {row["model"]: row for row in world.sweep()}
        assert rows["claude-opus-5"]["usd"] == pytest.approx(25.0)
        assert rows["claude-opus-5"]["usd_now"] == pytest.approx(20.0)
        assert rows["claude-haiku-4-5-20251001"]["usd_now"] == pytest.approx(0.5)
        assert pricing.successor("claude-haiku-5-5 >100k") == "claude-haiku-5-5 >100k"
        assert pricing.successor("gpt-9") is None

    def test_a_point_release_has_its_own_price(self):
        assert pricing.rates_for("claude-fable-5-2") == (8.0, 40.0, 0.2)
        assert pricing.rates_for("claude-fable-5-1")[2] == 0.25
        assert pricing.rates_for("claude-fable-5")[2] == 1.0
        assert pricing.rates_for("claude-opus-5-6") == (4.0, 20.0, 0.2)
        assert pricing.rates_for("claude-haiku-4-5-20251001") == (1.0, 5.0, 0.1)
        assert pricing.rates_for("some-other-model") is None

    def test_labels(self):
        assert pricing.model_label("claude-fable-5") == "Fable 5"
        assert pricing.model_label("claude-haiku-4-5-20251001") == "Haiku 4.5"
        assert pricing.model_label("claude-haiku-5-5 >100k") == "Haiku 5.5 >100k"


class TestPrune:
    @staticmethod
    def _age(path, days):
        then = time.time() - days * 86400
        os.utime(path, (then, then))
        return path

    def test_only_old_counted_side_files(self, world):
        main = self._age(world.write("aaa.jsonl", request("m1")), 30)
        old = self._age(world.write("aaa/subagents/agent-1.jsonl", request("m2")), 9)
        saved = self._age(world.write("aaa/tool-results/out.txt", "x" * 50), 9)
        self._age(world.write("aaa/subagents/agent-1.meta.json", "{}"), 9)
        self._age(world.write("aaa/subagents/workflows/wf_1/journal.jsonl", "{}\n"), 9)
        self._age(world.write("aaa/tool-results/page.pdf", "x"), 9)
        world.write("aaa/subagents/agent-2.jsonl", request("m3"))
        link = world.projects / "-p/aaa/subagents/agent-3.jsonl"
        link.symlink_to(main)
        world.sweep()
        unread = self._age(
            world.write("aaa/subagents/agent-4.jsonl", request("m5")), 9
        )
        found = UsageLedger(world.log).prunable([world.projects], 7 * 86400)
        assert {path for path, _ in found} == {old, saved}
        assert main.exists() and unread.exists()

    def test_the_command_deletes_and_the_costs_stay(self, world, monkeypatch, capsys):
        from claude_swap import cli

        self._age(world.write("aaa/subagents/agent-1.jsonl", request("m2")), 9)
        monkeypatch.setattr(
            "claude_swap.paths.get_backup_root", lambda: world.log.parent
        )
        monkeypatch.setattr(
            "claude_swap.paths.get_claude_config_home", lambda: world.projects.parent
        )
        monkeypatch.setattr("builtins.input", lambda _prompt: "n")
        cli._costs_command(["--prune"])
        assert "Nothing deleted" in capsys.readouterr().out
        assert list(world.projects.rglob("*.jsonl"))
        cli._costs_command(["--prune", "--yes"])
        assert "Deleted 1 files" in capsys.readouterr().out
        assert not list(world.projects.rglob("*.jsonl"))
        cli._costs_command([])
        out = capsys.readouterr().out
        assert "$20" in out and "Opus 5.5" in out and usage_ledger.UNASSIGNED in out
        assert (world.log / ".git").is_dir()
        cli._costs_command(["--json", "nothing-like-this"])
        assert json.loads(capsys.readouterr().out) == []


class TestDisk:
    def test_sizes_by_kind(self, world):
        world.write("aaa.jsonl", "x" * 100)
        world.write("aaa/subagents/agent-1.jsonl", "x" * 20)
        world.write("aaa/tool-results/out.txt", "x" * 3)
        assert usage_ledger.disk_use([world.projects]) == {
            "chats": 100, "subagents": 20, "tools": 3,
        }

    def test_the_sweep_process_reports_them_and_drops_the_old_cache(
        self, world, monkeypatch, capsys
    ):
        monkeypatch.setattr(usage_ledger, "project_roots", lambda: [world.projects])
        monkeypatch.setattr(os, "nice", lambda _n: 0, raising=False)
        stale = world.log.parent / "cache" / "lifetime.json"
        stale.parent.mkdir()
        stale.write_text("{}")
        old = world.write("aaa/subagents/agent-1.jsonl", request("m1"))
        TestPrune._age(old, 9)
        assert usage_ledger.main([str(world.log)]) == 0
        line = capsys.readouterr().out.splitlines()[-1]
        disk = json.loads(line.removeprefix("disk "))
        assert disk["old_files"] == 1 and disk["old_bytes"] == old.stat().st_size
        assert disk["log"] > 0 and not stale.exists() and old.exists()


class TestGit:
    def test_one_commit_a_day_unless_forced(self, world):
        world.write("aaa.jsonl", request("m1"))
        world.sweep()
        ledger = UsageLedger(world.log)
        assert ledger.commit("first")
        world.write("aaa.jsonl", request("m2"))
        world.sweep()
        assert not ledger.commit("second")
        assert ledger.commit("second", force=True)
        kept = subprocess.run(
            ["git", "-C", str(world.log), "ls-files"], capture_output=True, text=True
        ).stdout.split()
        assert kept == [".gitignore", "days/2026/12/01.jsonl", "ids/2026/12/01.bin"]
