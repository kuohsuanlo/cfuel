"""The limit-reset plan: what to press, what to hold, where to go next."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from claude_swap import brief, reset_plan
from claude_swap.reset_plan import BURN, KEEP, PRESS, WAIT, PlanAccount

NOW = 1_780_000_000.0
H = 3600.0
DAY = 24 * H


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def usage(
    pct: float,
    refill_h: float | None,
    *expires_h: float,
    fable: float | None = None,
    fable_expires_h: tuple[float, ...] = (),
) -> dict:
    window: dict = {"pct": pct}
    if refill_h is not None:
        window["resets_at"] = iso(NOW + refill_h * H)
    out: dict = {
        "seven_day": window,
        "resets": {
            "left": len(expires_h),
            "expires": [iso(NOW + h * H) for h in expires_h],
        },
    }
    if fable is not None:
        out["scoped"] = [{**window, "name": "Fable", "pct": fable}]
    if fable_expires_h:
        out["fable_resets"] = {
            "left": len(fable_expires_h),
            "expires": [iso(NOW + h * H) for h in fable_expires_h],
        }
    return out


def account(number: int, data: dict | None, **kw) -> PlanAccount:
    return PlanAccount(str(number), f"user{number}@example.com", data, **kw)


def plan(*accounts: PlanAccount, threshold: float = 99.0, models=()):
    return reset_plan.build_plan(accounts, NOW, threshold=threshold, models=models)


def kind(data: dict) -> str:
    return plan(account(1, data), account(2, usage(0, 100))).by_number["1"].kind


class TestAdvice:
    def test_spent_and_the_reset_expires_first_presses_now(self):
        assert kind(usage(99, 125, 75)) == PRESS

    def test_unspent_is_burned_first(self):
        assert kind(usage(0, 160, 75)) == BURN
        assert kind(usage(69, 135, 75)) == BURN

    def test_natural_refill_first_waits(self):
        assert kind(usage(99, 15, 75)) == WAIT
        assert kind(usage(99, 60, 75)) == WAIT

    def test_no_room_after_the_refill_presses_before_it(self):
        """Two hours between the refill and the expiry cannot burn a tank, so
        a reset held for then would have nothing to refill."""
        assert kind(usage(99, 73, 75)) == PRESS

    def test_a_distant_expiry_is_not_urgent(self):
        assert kind(usage(99, 24, 119 * 24)) == KEEP
        assert not brief.plan_lines(
            plan(account(1, usage(99, 24, 119 * 24)), account(2, usage(0, 9))),
            NOW, threshold=99, width=200, narrow=False,
        )

    def test_last_call_presses_whatever_was_used(self):
        item = plan(account(1, usage(30, 100, 2)), account(2, usage(0, 9))).advice[0]
        assert item.kind == PRESS and item.last_call
        assert kind(usage(0, 100, 2)) == BURN  # nothing to refill

    def test_expired_or_absent_resets_give_no_advice(self):
        assert not plan(account(1, usage(99, 100, -1))).advice
        assert not plan(account(1, usage(99, 100))).advice
        assert not plan(account(1, None)).advice

    def test_a_stored_percent_from_a_finished_week_is_not_spent(self):
        assert kind(usage(99, -1, 75)) == BURN

    def test_fable_only_reset_reads_the_fable_window(self):
        data = usage(10, 125, fable=100, fable_expires_h=(75,))
        item = plan(account(1, data)).advice[0]
        assert (item.kind, item.window) == (PRESS, "Fable")

    def test_a_dry_fleet_presses_the_active_account(self):
        """Everything spent and every reset told to wait: work stops unless
        one is used, and the active one needs no switch."""
        result = plan(
            account(1, usage(99, 15, 75)),
            account(2, usage(99, 40, 75), is_active=True),
        )
        item = result.by_number["2"]
        assert item.kind == PRESS and item.fleet_dry
        assert result.by_number["1"].kind == WAIT


class TestOrder:
    def test_spend_by_is_the_earlier_of_refill_and_reset_expiry(self):
        assert reset_plan.spend_by_ts(usage(0, 160, 75), NOW) == NOW + 75 * H
        assert reset_plan.spend_by_ts(usage(0, 15, 75), NOW) == NOW + 15 * H
        assert reset_plan.spend_by_ts(usage(0, 160), NOW) == NOW + 160 * H
        assert reset_plan.spend_by_ts({}, NOW) is None

    def test_next_prefers_the_expiring_reset_over_the_sooner_week(self):
        result = plan(
            account(8, usage(69, 135, 75), is_active=True),
            account(6, usage(0, 89)),       # refills first, holds no reset
            account(1, usage(0, 162, 75)),  # reset expires before that
            account(7, usage(0, 140, 75)),  # same expiry, refills sooner
            account(2, usage(99, 125, 75)),  # spent: not a destination
        )
        assert result.next_number == "7"
        assert [item.number for item in result.of(BURN)] == ["8", "7", "1"]

    def test_disabled_accounts_are_not_next(self):
        result = plan(
            account(1, usage(50, 100), is_active=True),
            account(2, usage(0, 50), disabled=True),
        )
        assert result.next_number is None


class TestPace:
    def test_counts_what_has_to_burn_before_the_expiry(self):
        result = plan(
            account(1, usage(69, 135, 75), is_active=True),
            account(2, usage(0, 140, 75)),
            account(3, usage(99, 15, 75)),
        )
        speed = reset_plan.pace(result, 1 / 360, NOW, threshold=99)
        assert speed.needed == pytest.approx(0.30 + 0.99 + 0.99)
        assert speed.can_burn == pytest.approx(7.5)
        assert speed.enough
        assert not reset_plan.pace(result, 1 / 3600, NOW, threshold=99).enough

    def test_idle_projects_nothing(self):
        result = plan(account(1, usage(0, 135, 75)))
        assert reset_plan.pace(result, 0.0, NOW, threshold=99) is None
        assert reset_plan.pace(result, None, NOW, threshold=99) is None


def text(lines) -> list[str]:
    return ["".join(chunk for chunk, _ in line) for line in lines]


class TestBrief:
    ACCOUNTS = (
        account(1, usage(0, 160, 75, fable=0)),
        account(2, usage(99, 125, 75, fable=41)),
        account(8, usage(69, 135, 75, fable=63), is_active=True),
    )

    @pytest.mark.parametrize("width", [32, 36, 46, 80])
    def test_every_line_fits_and_keeps_the_percent(self, width):
        result = plan(*self.ACCOUNTS)
        rows = brief.table_lines(
            self.ACCOUNTS, result, NOW, threshold=99, width=width
        )
        speed = reset_plan.pace(result, 1 / 336, NOW, threshold=99)
        rows_plan = brief.plan_lines(
            result, NOW, threshold=99, width=width, narrow=True,
            pct_per_s=1 / 336, speed=speed,
        )
        assert all(brief.cells(line) <= width for line in text(rows + rows_plan))
        table = text(rows)
        assert "99%" in table[2] and "41%" in table[2] and "PRESS" in table[2][:35]
        assert table[3].startswith("▶ 8  69%")

    def test_the_email_only_appears_when_it_fits(self):
        def row(width):
            return text(brief.table_lines(
                self.ACCOUNTS, plan(*self.ACCOUNTS), NOW, threshold=99, width=width
            ))[1]

        assert "user1@example.com" in row(80)
        assert "@" not in row(46) and "user1" in row(46)

    def test_5h_column_only_when_some_account_has_the_limit(self):
        limited = usage(10, 100)
        limited["five_hour"] = {"pct": 44.0}
        both = (account(1, limited), account(2, usage(20, 100)))
        table = text(brief.table_lines(both, plan(*both), NOW, threshold=99, width=60))
        assert "5h" in table[0] and "44%" in table[1]
        assert "5h" not in text(brief.table_lines(
            self.ACCOUNTS, plan(*self.ACCOUNTS), NOW, threshold=99, width=60
        ))[0]

    def test_active_and_nearly_spent_says_press_here(self):
        result = plan(
            account(1, usage(96, 135, 75), is_active=True), account(2, usage(0, 100))
        )
        first = text(brief.plan_lines(
            result, NOW, threshold=99, width=200, narrow=False
        ))[0]
        assert "PRESS" in first and "/limit-reset" in first and "no switch" in first

    def test_fit_counts_wide_characters(self):
        assert brief.cells("測試a") == 5
        assert text([brief.fit([("測試測試", "plain")], 5)]) == ["測試…"]
