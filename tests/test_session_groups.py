"""Which session names count as one: evidence first, then resemblance."""

from __future__ import annotations

from claude_swap.session_groups import group_names, shown


def session(*names, parent=None, usd=1.0):
    return {"names": list(names), "parent": parent, "repos": {"me/game": usd}}


def rows(*names, repo="me/game", usd=10.0, day="2026-12-01"):
    return [{"session": n, "repo": repo, "usd": usd, "day": day} for n in names]


def test_a_rename_carries_the_old_name_along():
    got = group_names(
        {"a": session("dev-multi", "multi"), "b": session("skin", "art")},
        rows("dev-multi", "multi", "skin", "art"),
    )
    assert got == {"dev-multi": "multi", "skin": "art"}


def test_a_name_still_in_use_is_not_taken_over_by_a_rename():
    got = group_names(
        {"a": session("art", "multi"), "b": session("art")}, rows("art", "multi")
    )
    assert got == {}


def test_an_opening_sentence_goes_to_what_the_session_became():
    line = "you are the previous one, carry on"
    got = group_names(
        {
            "aaaaaaaa": session(f"{line} (Branch)"),
            "bbbbbbbb": session(f"{line} (Branch 2)", "marketing", parent="aaaaaaaa"),
        },
        rows(line, "marketing", "aaaaaaaa"),
    )
    assert got[line] == "marketing"


def test_a_branch_nobody_named_goes_to_where_it_was_branched_from():
    got = group_names(
        {
            "a": session("community"),
            "b": session("/compact (Branch)", parent="a"),
            "c": session("what now (Branch)", parent="b"),
            "d": session("lost (Branch)", parent="d"),  # points at itself
        },
        rows("community", "/compact", "what now"),
    )
    assert got == {"/compact": "community", "what now": "community"}


def test_slips_short_forms_and_versions_join_the_dearest():
    names = (
        "kenshi-multiplayer", "kenshi-multiplater", "kenshi-entity-mech",
        "kenshi-entity-mechanism", "endrod", "26-4-endrod", "BetterFishing",
        "betterfishingplugin",
    )
    logged = [row for i, n in enumerate(names) for row in rows(n, usd=100.0 - i)]
    got = group_names({n: session(n) for n in names}, logged)
    assert got == {
        "kenshi-multiplater": "kenshi-multiplayer",
        "kenshi-entity-mechanism": "kenshi-entity-mech",
        "26-4-endrod": "endrod",
        "betterfishingplugin": "BetterFishing",
    }


def test_the_general_name_wins_over_a_special_one():
    got = group_names(
        {"a": session("yt"), "b": session("YT_Shine")},
        rows("yt") + rows("YT_Shine", usd=500.0),
    )
    assert got == {"YT_Shine": "yt"}


def test_neighbours_that_only_look_alike_stay_apart():
    names = (
        "geyserMC", "gaysirMC", "kenshi-map", "kenshi-art", "kenshi-tester",
        "kenshi-shop", "kenshi", "betterwarpsign", "BetterWarpPlugin",
        "lobby-1", "lobby-2",
    )
    assert group_names({n: session(n) for n in names}, rows(*names)) == {}


def test_a_likeness_needs_the_same_work_behind_it():
    got = group_names(
        {"a": session("website"), "b": session("shop-website")},
        rows("website") + rows("shop-website", repo="me/other"),
    )
    assert got == {}


def test_orphans_go_by_mention_then_by_repo_then_stay():
    logged = (
        rows("marketing") + rows("website", repo="me/site")
        + rows("do what marketing did", repo="me/unknown")
        + rows("fix the header", repo="me/site")
        + rows("0123abcd", repo="me/elsewhere")
        + rows("no idea at all", "chat", repo="(unassigned)")
    )
    got = group_names({"a": session("marketing"), "b": session("website")}, logged)
    assert got == {"do what marketing did": "marketing", "fix the header": "website"}


def test_the_last_answer_holds_once_the_transcripts_are_gone():
    logged = rows("old-name", "new-name")
    before = group_names({"a": session("old-name", "new-name")}, logged)
    assert before == {"old-name": "new-name"}
    assert group_names({}, logged, before) == before


def test_only_the_suffix_claude_code_adds_is_dropped():
    assert shown("art (Branch 3)") == shown("art (2)") == "art"
    assert shown("art (old)") == "art (old)"
