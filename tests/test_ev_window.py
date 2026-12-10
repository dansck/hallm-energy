"""The latest off-peak window of a top-up, found by walking back from the deadline."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.hallm_energy.energy_core.ev import latest_nt_window

DAY = datetime(2026, 10, 28, tzinfo=UTC)
H = timedelta(hours=1)
NOW = DAY  # 00:00


def at(hour: float) -> datetime:
    return DAY + hour * H


def iv(start: float, end: float, nt: bool):
    return (at(start), at(end), nt)


# VT 0-10, NT 10-13, VT 13-14, NT 14-16, VT 16-24
SPLIT = (iv(0, 10, False), iv(10, 13, True), iv(13, 14, False), iv(14, 16, True),
         iv(16, 24, False))


def window(intervals, *, deadline=17.0, needed=3.0, now=NOW, margin=1.0):
    return latest_nt_window(intervals=intervals, now=now, deadline_at=at(deadline),
                            hours_needed=needed, margin_h=margin)


def test_split_off_peak_blocks_give_the_latest_stretches_in_order():
    w = window(SPLIT)  # deadline 17:00, margin 1 h: nothing may run after 16:00
    assert w.reason == "ok" and w.short_h == 0.0
    assert w.segments == ((at(12), at(13)), (at(14), at(16)))
    assert w.start == at(12) and w.end == at(16)


def test_one_block_is_enough_when_it_is_long_enough():
    w = window(SPLIT, needed=2.0)
    assert w.segments == ((at(14), at(16)),)


def test_a_part_of_a_block_is_taken_from_its_end():
    w = window(SPLIT, needed=1.5)
    assert w.segments == ((at(14.5), at(16)),)


def test_a_deadline_inside_peak_plans_into_the_off_peak_before_it():
    w = window(SPLIT, deadline=20.0, needed=2.0)  # 19:00 is peak, 16:00-19:00 is skipped
    assert w.reason == "ok" and w.segments == ((at(14), at(16)),)


def test_the_margin_before_the_deadline_is_kept():
    w = window(SPLIT, deadline=16.0, needed=2.0)  # nothing after 15:00
    assert w.segments == ((at(12), at(13)), (at(14), at(15)))
    assert w.end == at(15) and w.reason == "ok"


def test_too_little_off_peak_time_gives_all_of_it_and_the_shortfall():
    w = window(SPLIT, needed=6.0, now=at(9))
    assert w.reason == "nt_insufficient"
    assert w.short_h == 1.0
    assert w.segments == ((at(10), at(13)), (at(14), at(16)))


def test_only_the_time_from_now_counts():
    w = window(SPLIT, needed=5.0, now=at(11))
    assert w.reason == "nt_insufficient" and w.short_h == 1.0
    assert w.segments == ((at(11), at(13)), (at(14), at(16)))


def test_no_off_peak_before_the_deadline_gives_no_segments_and_all_missing():
    peak = (iv(0, 24, False),)
    w = window(peak)
    assert w.reason == "nt_insufficient" and w.segments == () and w.short_h == 3.0
    assert w.start is None and w.end is None


def test_no_schedule_is_unknown_never_off_peak():
    assert window(None).reason == "schedule_unknown"
    assert window(()).reason == "schedule_unknown"
    assert window(None).segments == ()


def test_a_schedule_that_does_not_reach_the_deadline_is_not_claimed():
    short = (iv(0, 10, False), iv(10, 15, True))  # nothing known from 15:00 to the end 16:00
    w = window(short, needed=2.0)
    assert w.reason == "schedule_not_covering" and w.segments == ()


def test_a_gap_met_before_the_energy_is_placed_is_not_claimed():
    gap = (iv(0, 10, False), iv(14, 16, True))  # 10-14 unknown
    assert window(gap, needed=3.0).reason == "schedule_not_covering"
    assert window(gap, needed=2.0).reason == "ok"  # placed before the gap is reached


def test_no_time_before_the_margin_is_no_window():
    w = window(SPLIT, deadline=0.5, now=NOW)
    assert w.reason == "no_time_left" and w.segments == ()


def test_adjacent_off_peak_intervals_merge():
    adj = (iv(0, 12, False), iv(12, 14, True), iv(14, 16, True), iv(16, 24, False))
    w = window(adj, needed=3.0)
    assert w.segments == ((at(13), at(16)),)
