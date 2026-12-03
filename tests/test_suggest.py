from collections import Counter
from datetime import date, timedelta

import pytest

from horae.passes import suggest

from .conftest import MONDAY, at


@pytest.fixture(scope="module")
def week():
    return {d["date"]: d for d in suggest.build(date.fromisoformat(MONDAY))}


def spans(day):
    return [(b["start"], b["end"], b["kind"]) for b in day["blocks"]]


def test_no_overlaps_and_half_hour_grid(week):
    for d in week.values():
        s = sorted(spans(d))
        assert all(b[0] >= a[1] for a, b in zip(s, s[1:]))
        for start, end, _ in s:
            assert start.minute in (0, 30) and end.minute in (0, 30)


def test_work_from_agent_and_github_activity(week):
    tue = week["2026-03-03"]
    work = [b for b in tue["blocks"] if b["kind"] == "work"]
    assert [(b["start"], b["end"]) for b in work] == [(at(3, "09:00"), at(3, "11:00"))]
    assert work[0]["project"] == "acme" and work[0]["task_id"] == "T1"  # repo name = task name


def test_meeting_mapped_via_past_booking(week):
    m = next(b for b in week["2026-03-03"]["blocks"] if b["kind"] == "meeting")
    assert (m["title"], m["task_id"], m["list_id"]) == ("ACME sync", "T2", "L1")
    assert (m["start"], m["end"]) == (at(3, "14:00"), at(3, "15:00"))  # snapped


def test_notes_cancel_meetings_and_zoom_adds_calls(week):
    wed = week["2026-03-04"]
    assert not wed.get("off")  # "worked offline" is not a day off
    # a call not in the calendar keeps its own title (and maps by it)
    assert [b["title"] for b in wed["blocks"]] == ["Pairing (2 participants)"]
    assert wed["blocks"][0]["list_id"] is None
    flag = "zoom call 'Pairing (2 participants)' 16:00-17:00 isn't in the calendar"
    assert flag in wed["flags"]
    assert any("cancelled meeting 'Team weekly'" in f for f in wed["flags"])
    assert any("note: worked offline" in f for f in wed["flags"])


def test_days_off_from_calendar_and_notes(week):
    assert week["2026-03-06"]["off"] == "Vacation (OOO)" and not week["2026-03-06"]["blocks"]
    assert week["2026-03-07"]["off"] == "day off"


def test_desk_sessions_bound_work_time(week):
    thu = week["2026-03-05"]
    assert thu["desk_hours"] == 4.0
    # the desk session with evidence counts in full; the agent commit at
    # 20:00, while the desktop was idle, is dropped
    assert [(b["start"], b["end"]) for b in thu["blocks"]] == [(at(5, "09:30"), at(5, "11:30"))]
    # the ride 14:30-15:30 is taken out of the session without evidence
    assert any("desk time without work signals 14:00–14:30" in f for f in thu["flags"])
    assert any("desk time without work signals 15:30–16:00" in f for f in thu["flags"])


def test_times_away_drop_evidence(week):
    # an agent committed during Monday's run: no work; the night before Tue
    # makes no day off
    mon, tue = week["2026-03-02"], week["2026-03-03"]
    assert mon["blocks"] == [] and not mon.get("off") and not tue.get("off")


def test_desk_bins_keeps_evidence_outside_the_watched_span():
    seven, ten = at(5, "07:00"), at(5, "10:00")
    bins = {seven: Counter({("p", "r"): 1}), ten: Counter({("p", "r"): 1})}
    desk = dict(covered=(at(5, "08:00"), at(5, "22:00")), sessions=[(ten, ten + timedelta(hours=1))])
    out = suggest.desk_bins(bins, desk, [])
    assert seven in out and len(out) == 1 + 12
    assert suggest.desk_bins(bins, None, []) is bins


def test_absorb_short_folds_into_same_project():
    a = dict(start=at(3, "09:00"), end=at(3, "11:00"), kind="work", project="p", repos=["x"])
    b = dict(start=at(3, "11:00"), end=at(3, "11:30"), kind="work", project="p", repos=["y"])
    out = suggest.absorb_short([a, b])
    assert len(out) == 1 and out[0]["end"] == at(3, "11:30") and out[0]["repos"] == ["x", "y"]


def test_meetings_win_over_times_away_and_short_blocks_dont_fold_into_them():
    from horae.config import Projects
    from .test_timeline import Listed, build, iv
    recs = [dict(type="event", role="scheduled", subject=dict(title="Call"), **iv(4, "12:30", "13:00")),
            dict(type="running", role="absence", **iv(4, "12:00", "13:00")),
            *[dict(type="edit", role="work", subject=dict(repo="acme/api"),
                   start=at(4, hm).isoformat()) for hm in ("11:00", "11:30", "11:50", "13:40")]]
    tl = build(Listed("s", recs))
    day = at(4, "00:00").date()
    d = suggest.suggest_day(day, tl, Projects(), {}, {}, {}, None, away=suggest.day_away(tl, day))
    # the half hour after the run is folded into the morning block, which
    # grows backwards, not into the run
    assert [(b["kind"], b["start"], b["end"]) for b in d["blocks"]] == [
        ("work", at(4, "10:30"), at(4, "12:00")), ("meeting", at(4, "12:30"), at(4, "13:00"))]
    assert "'Call' 12:30-13:00 overlaps running 12:00–13:00 (s)" in d["flags"]
