"""The top-up planned into off-peak time: window, deferral, car limit, fallbacks."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from custom_components.hallm_energy.energy_core.ev_plan import TariffFacts
from custom_components.hallm_energy.ev_flow import EvShadow
from tests.test_ev_flow import (
    _calendar,
    _car,
    _ev_config,
    _intents,
    _wallbox,
    _wallbox_config,
)
from tests.test_inputs import NOW

H = timedelta(hours=1)
NT_NOW = TariffFacts(True, 1.0, True)
PEAK_NOW = TariffFacts(False, 1.0, True)


@pytest.fixture(autouse=True)
def _clock(freezer):
    freezer.move_to(NOW)


def iv(start_h, end_h, nt):
    return (NOW + start_h * H, NOW + end_h * H, nt)


def dt(value):
    return datetime.fromisoformat(value)


async def evaluate(hass, *, soc, deadline_h, intervals, summary="EV 100", at_h=0.0,
                   tariff=NT_NOW, config=None):
    _car(hass, soc=soc)
    start = (NOW + deadline_h * H).isoformat()
    _calendar(hass, [{"start": start, "end": start, "summary": summary}])
    shadow = EvShadow(hass, config or _ev_config())
    await shadow.async_refresh_calendar(NOW)
    return shadow.evaluate(NOW + at_h * H, None, True, tariff=lambda d: tariff,
                           nt_intervals=intervals)


# NT 0-3, VT 3-8, NT 8-10, VT 10-14
SCHEDULE = (iv(0, 3, True), iv(3, 8, False), iv(8, 10, True), iv(10, 14, False))


async def test_the_top_up_is_planned_into_the_latest_off_peak_stretch(hass):
    report = await evaluate(hass, soc="80", deadline_h=11, intervals=SCHEDULE)
    request = report["request"]
    needed = request["hours_needed_at_max"]
    assert request["planned_reason"] == "deferred"
    assert request["planned_window_reason"] == "ok"
    assert request["planned_in_peak_hours"] == 0.0
    assert len(request["planned_windows"]) == 1
    # the deadline is 11:00-equivalent, the margin leaves 10: the stretch ends there
    assert dt(request["planned_end"]) == NOW + 10 * H
    assert abs((dt(request["planned_start"]) - (NOW + (10 - needed) * H)).total_seconds()) < 300
    assert request["planned_windows"] == [
        {"start": request["planned_start"], "end": request["planned_end"]}]
    assert report["grid_charge"]["allowed"] is False  # now is off-peak but not yet the window
    assert abs((dt(request["car_limit_raise_at"]) - dt(request["planned_start"]))
               .total_seconds() + 900) < 1


async def test_split_off_peak_blocks_give_several_windows(hass):
    # 50 % to 100 % needs about 3.5 h: all of 8-10 and the end of 0-3
    report = await evaluate(hass, soc="50", deadline_h=11, intervals=SCHEDULE)
    request = report["request"]
    assert [(dt(w["start"]) - NOW) / H for w in request["planned_windows"]][1] == 8.0
    assert len(request["planned_windows"]) == 2
    assert dt(request["planned_start"]) == dt(request["planned_windows"][0]["start"])
    assert dt(request["planned_end"]) == NOW + 10 * H
    assert request["planned_in_peak_hours"] == 0.0
    assert report["grid_charge"]["allowed"] is False


async def test_inside_the_planned_stretch_the_charge_runs(hass):
    report = await evaluate(hass, soc="80", deadline_h=11, intervals=SCHEDULE, at_h=9.0)
    assert report["grid_charge"]["allowed"] is True
    assert report["request"]["planned_reason"] == "running_late"
    assert dt(report["request"]["planned_start"]) == NOW + 9 * H


async def test_a_deadline_inside_peak_plans_into_the_off_peak_before_it(hass):
    report = await evaluate(hass, soc="80", deadline_h=13, intervals=SCHEDULE)
    request = report["request"]  # 12:00 margin point is peak: the window is the 8-10 stretch
    assert dt(request["planned_end"]) == NOW + 10 * H
    assert request["planned_reason"] == "deferred" and request["planned_in_peak_hours"] == 0.0


async def test_too_little_off_peak_time_is_reported_and_peak_waits_as_before(hass):
    only_early = (iv(0, 3, True), iv(3, 20, False))
    # the whole top-up (about 1.4 h) does not fit before the deadline, but the off-peak
    # stretch now is used
    inside = await evaluate(hass, soc="80", deadline_h=2.0, intervals=only_early)
    request = inside["request"]
    assert request["planned_window_reason"] == "nt_insufficient"
    assert request["planned_in_peak_hours"] > 0
    assert dt(request["planned_start"]) == NOW
    assert inside["grid_charge"]["allowed"] is True  # off-peak now: not deferred
    # peak now and the off-peak time is far away: wait (the tariff gate decides later)
    only_late = (iv(0, 5, False), iv(5, 6, True), iv(6, 20, False))
    peak = await evaluate(hass, soc="80", deadline_h=8.0, intervals=only_late, tariff=PEAK_NOW)
    assert peak["request"]["planned_window_reason"] == "nt_insufficient"
    assert peak["request"]["planned_in_peak_hours"] == pytest.approx(0.4, abs=0.1)
    assert peak["grid_charge"]["allowed"] is False


async def test_no_off_peak_before_the_deadline_falls_back_to_the_tariff_blind_plan(hass):
    all_peak = (iv(0, 20, False),)
    report = await evaluate(hass, soc="80", deadline_h=8.0, intervals=all_peak,
                            tariff=PEAK_NOW)
    request = report["request"]
    assert request["planned_windows"] is None
    assert request["planned_window_reason"] == "nt_insufficient"
    assert request["planned_in_peak_hours"] > 0
    assert dt(request["planned_start"]) > NOW  # the old formula, nothing is claimed


async def test_an_unknown_or_uncovering_schedule_behaves_as_before_and_says_why(hass):
    unknown = await evaluate(hass, soc="80", deadline_h=40, intervals=None)
    assert unknown["request"]["planned_window_reason"] == "schedule_unknown"
    assert unknown["request"]["planned_windows"] is None
    needed = unknown["request"]["hours_needed_at_max"]
    old_start = NOW + (40 - needed - 1.0) * H
    assert abs((dt(unknown["request"]["planned_start"]) - old_start).total_seconds()) < 300
    holes = (iv(0, 3, True), iv(30, 38, True))  # the end of the horizon is not known
    gap = await evaluate(hass, soc="80", deadline_h=40, intervals=holes)
    assert gap["request"]["planned_window_reason"] == "schedule_not_covering"
    assert dt(gap["request"]["planned_start"]) == dt(unknown["request"]["planned_start"])


async def test_without_a_schedule_a_request_below_the_hold_level_still_charges_at_once(hass):
    report = await evaluate(hass, soc="60", deadline_h=40, intervals=None)
    assert report["request"]["planned_start"] is None
    assert report["grid_charge"]["allowed"] is True


async def test_a_request_below_the_hold_level_now_waits_for_the_latest_off_peak_time(hass):
    schedule = (iv(0, 3, True), iv(3, 30, False), iv(30, 38, True), iv(38, 50, False))
    report = await evaluate(hass, soc="60", deadline_h=40, intervals=schedule)
    request = report["request"]
    assert request["planned_reason"] == "deferred" and request["planned_in_peak_hours"] == 0.0
    assert dt(request["planned_start"]) >= NOW + 30 * H
    assert report["grid_charge"]["allowed"] is False


async def test_a_request_whose_target_is_the_hold_level_also_waits_for_off_peak(hass):
    schedule = (iv(0, 3, True), iv(3, 30, False), iv(30, 38, True), iv(38, 50, False))
    report = await evaluate(hass, soc="60", deadline_h=40, intervals=schedule, summary="EV 80")
    assert report["request"]["planned_reason"] == "deferred"
    assert report["grid_charge"]["allowed"] is False
    assert report["car_limit_desired"] is None  # the car limit stays where it is


async def test_below_the_mobility_floor_the_car_charges_at_once(hass):
    schedule = (iv(0, 3, True), iv(3, 30, False), iv(30, 38, True), iv(38, 50, False))
    report = await evaluate(hass, soc="35", deadline_h=40, intervals=schedule)
    assert report["request"]["planned_start"] is None
    assert report["request"]["planned_reason"] == "no_deferral"
    assert report["grid_charge"]["allowed"] is True


async def test_the_car_limit_goes_up_before_the_first_off_peak_stretch_of_the_plan(hass):
    shared = {"soc": "50", "deadline_h": 11, "intervals": SCHEDULE}
    first = await evaluate(hass, **shared)
    start = (dt(first["request"]["planned_start"]) - NOW) / H
    # the tariff-blind rule would still say nothing: the deadline is far
    assert first["car_limit_desired"] is None
    due = await evaluate(hass, **shared, at_h=start - 0.2)
    assert due["car_limit_desired"] == 100.0
    early = await evaluate(hass, **shared, at_h=start - 0.5)
    assert early["car_limit_desired"] is None


async def test_a_deferred_plan_only_pauses_the_wallbox(hass):
    _wallbox(hass, paused="off", intensity="16", dynamic="off")
    report = await evaluate(hass, soc="80", deadline_h=11, intervals=SCHEDULE,
                            config=_wallbox_config())
    assert _intents(report) == {("pause", True)}
    inside = await evaluate(hass, soc="80", deadline_h=11, intervals=SCHEDULE,
                            config=_wallbox_config(), at_h=9.0)
    assert ("pause", True) not in _intents(inside)
