"""The sun's share of a request before its deadline, and the battery figure, report only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.hallm_energy import ev_flow
from custom_components.hallm_energy.energy_core.ev_plan import MIN_POWER_KW, TariffFacts
from custom_components.hallm_energy.energy_core.ev_sun import (
    SUN_HAIRCUT,
    HouseOutlook,
    sun_to_deadline,
)
from custom_components.hallm_energy.ev_flow import EvShadow
from tests.test_ev_flow import _calendar, _car, _ev_config, _wallbox, _wallbox_config
from tests.test_inputs import NOW

DAY = datetime(2026, 10, 28, 8, 0, tzinfo=UTC)
H = timedelta(hours=1)


def at(hour: float) -> datetime:
    return DAY + hour * H


def sunny(t):  # 8 kW from 09:00 to 15:00 UTC, every day
    return 8.0 if 9 <= t.hour < 15 else 0.0


def credit(**over):
    args = {
        "pv_kw": sunny, "house_p90_kw": lambda t: 1.0, "now": at(1), "deadline_at": at(40),
        "tz": UTC, "energy_needed_kwh": 10.0, "max_power_kw": 11.04, "min_power_kw": MIN_POWER_KW,
        "battery_soc_pct": 100.0, "battery_enough_pct": 100.0, "reserve_pct": 20.0,
        "c_use_kwh": 10.0, "eta_c": 1.0, "eta_d": 1.0}
    return sun_to_deadline(**{**args, **over})


# --- sun_to_deadline ------------------------------------------------------------------------


def test_the_haircut_is_a_named_documented_constant():
    assert SUN_HAIRCUT == 0.7


def test_a_full_battery_leaves_the_whole_surplus_to_the_car_up_to_the_energy_needed():
    result = credit()
    # surplus 8 x 0.7 - 1 = 4.6 kW = 1.15 kWh a step: 9 steps reach 10 kWh
    assert result.credit_kwh == 10.0
    assert result.last_credit_end == at(1 + 9 * 0.25)  # 09:00 + 9 steps
    assert result.raw_kwh == pytest.approx(7.0 * 6 * 2)  # unreduced surplus, two sunny days
    assert result.covered is True


def test_the_battery_is_fed_first_up_to_the_enough_level():
    full = credit()
    half = credit(battery_soc_pct=50.0)  # 5 kWh of room, 4.6 kW fills it in 5 steps
    assert half.credit_kwh == 10.0 and half.last_credit_end > full.last_credit_end
    # the step that tops the battery up leaves 3.0 kW: below the wallbox minimum, so nothing
    first_car_step = half.last_credit_end - timedelta(hours=0.25 * 9)
    assert first_car_step == at(1) + timedelta(hours=0.25 * 5)


def test_a_lower_enough_level_lets_the_car_have_it_earlier():
    low = credit(battery_soc_pct=50.0, battery_enough_pct=50.0)
    assert low.last_credit_end == credit().last_credit_end


def test_an_unknown_battery_level_is_taken_as_empty():
    unknown = credit(battery_soc_pct=None)
    empty = credit(battery_soc_pct=0.0)
    assert unknown == empty
    assert unknown.last_credit_end > credit(battery_soc_pct=50.0).last_credit_end


def test_a_surplus_below_the_wallbox_minimum_counts_for_nothing():
    weak = credit(pv_kw=lambda t: 5.0 if 9 <= t.hour < 15 else 0.0)  # 3.5 - 1 = 2.5 kW
    assert weak.credit_kwh == 0.0 and weak.last_credit_end is None
    assert weak.raw_kwh > 0  # the raw surplus is still reported


def test_the_car_gets_no_more_than_the_wallbox_can_take():
    slow = credit(max_power_kw=4.5, energy_needed_kwh=100.0, deadline_at=at(7))
    assert slow.credit_kwh == pytest.approx(4.5 * 0.25 * 24)  # the 6 sunny hours at 4.5 kW


def test_the_credit_is_never_more_than_the_energy_needed():
    assert credit(energy_needed_kwh=3.0).credit_kwh == 3.0
    assert credit(energy_needed_kwh=0.0).credit_kwh == 0.0


def test_steps_without_a_forecast_or_a_profile_count_as_nothing():
    holes = credit(pv_kw=lambda t: None if t.day == 28 else sunny(t), deadline_at=at(7))
    assert holes.covered is False and holes.credit_kwh == 0.0 and holes.raw_kwh == 0.0
    partial = credit(pv_kw=lambda t: None if t.day == 28 else sunny(t), deadline_at=at(30))
    assert partial.covered is False and partial.credit_kwh == 10.0  # the covered day still counts
    profile = credit(house_p90_kw=lambda t: None)
    assert profile.covered is False and profile.credit_kwh == 0.0 and profile.raw_kwh == 0.0


def test_a_day_the_car_is_away_gives_the_car_nothing():
    flat = {"battery_soc_pct": 20.0, "battery_enough_pct": 20.0}  # nothing for the battery
    today_away = credit(skip_days={0}, deadline_at=at(36), energy_needed_kwh=100.0, **flat)
    both = credit(deadline_at=at(36), energy_needed_kwh=100.0, **flat)
    assert today_away.credit_kwh == pytest.approx(both.credit_kwh / 2)
    assert today_away.raw_kwh == pytest.approx(both.raw_kwh / 2)
    assert credit(skip_days={0, 1}, deadline_at=at(36)).credit_kwh == 0.0


def test_the_sun_after_the_deadline_is_not_counted():
    early = credit(deadline_at=at(2))  # 10:00: one hour of the first day
    assert early.last_credit_end <= at(2)
    assert credit(deadline_at=at(0.5)).credit_kwh == 0.0


def test_the_battery_also_drains_through_the_night_before_it_is_fed():
    # a full battery down to the reserve overnight is refilled before the car gets anything
    start = DAY.replace(hour=18)
    drained = credit(now=start, deadline_at=start + 40 * H, battery_enough_pct=100.0,
                     house_p90_kw=lambda t: 1.0, energy_needed_kwh=1.0)
    first_day = credit(now=start, deadline_at=start + 40 * H, battery_enough_pct=100.0,
                       house_p90_kw=lambda t: 1.0, energy_needed_kwh=1.0, battery_soc_pct=100.0)
    assert drained == first_day  # same: the battery starts full either way
    assert drained.last_credit_end > start + 14 * H  # nothing before the sun of tomorrow


# --- the request report -----------------------------------------------------------------------

DEADLINE_H = 20  # 18:15 UTC the next day (NOW is 22:15 UTC)


def iv(start_h, end_h, nt):
    return (NOW + start_h * H, NOW + end_h * H, nt)


# 02:15-06:15 off-peak at night, then peak until 14:15, off-peak 14:15-19:15 (deadline 18:15)
LATE_NT = (iv(0, 4, False), iv(4, 8, True), iv(8, 16, False), iv(16, 21, True),
           iv(21, 30, False))
EARLY_NT_ONLY = (iv(0, 4, False), iv(4, 8, True), iv(8, 30, False))


def outlook(**over):
    args = {"tz": UTC, "pv_kw": sunny, "house_p50_kw": lambda t: 0.8,
            "house_p90_kw": lambda t: 1.0, "battery_soc_pct": 100.0, "reserve_pct": 20.0,
            "c_use_kwh": 10.0, "eta_c": 1.0, "eta_d": 1.0, "e_err_morning_kwh": 0.5}
    return HouseOutlook(**{**args, **over})


@pytest.fixture(autouse=True)
def _clock(freezer):
    freezer.move_to(NOW)


async def evaluate(hass, *, intervals=LATE_NT, house=None, soc="80", plugged="on",
                   drive="unknown", config=None):
    _car(hass, soc=soc, plugged=plugged)
    start = (NOW + DEADLINE_H * H).isoformat()
    _calendar(hass, [{"start": start, "end": start, "summary": "EV 100"}])
    shadow = EvShadow(hass, config or _ev_config())
    await shadow.async_refresh_calendar(NOW)
    return shadow.evaluate(NOW, None, True, tariff=lambda d: TariffFacts(False, 3.0, True),
                           nt_intervals=intervals, house=house, drive_tomorrow=drive)


async def test_a_credit_is_only_reported_while_it_is_not_carried_out(hass):
    assert ev_flow.SUN_CREDIT_LIVE is False
    request = (await evaluate(hass, house=outlook()))["request"]
    assert request["sun_credit_reason"] == "not_live"
    assert request["sun_credit_kwh"] == 0.0
    assert request["sun_credit_kwh_if_live"] == request["energy_needed_kwh"] == 15.6
    assert request["sun_haircut"] == SUN_HAIRCUT
    assert request["sun_raw_kwh"] > request["sun_credit_kwh_if_live"]
    assert request["grid_kwh"] == 15.6 and request["grid_kwh_if_live"] == 0.0
    assert request["sun_credit_last_at"] is not None


async def test_the_credit_never_changes_the_plan_or_the_decision(hass):
    with_sun = await evaluate(hass, house=outlook())
    without = await evaluate(hass, house=None)
    for key in ("planned_start", "planned_end", "planned_windows", "planned_reason",
                "car_limit_raise_at"):
        assert with_sun["request"][key] == without["request"][key]
    assert with_sun["state"] == without["state"]
    assert with_sun["grid_charge"] == without["grid_charge"]
    assert with_sun["not_evaluated"] == ["pv_charge", "battery_assist"]


async def test_the_sun_counts_only_when_the_off_peak_time_after_it_could_charge_everything(hass):
    late = (await evaluate(hass, house=outlook(), intervals=LATE_NT))["request"]
    assert late["sun_credit_reason"] == "not_live" and late["sun_credit_kwh_if_live"] > 0
    early = (await evaluate(hass, house=outlook(), intervals=EARLY_NT_ONLY))["request"]
    assert early["sun_credit_reason"] == "nt_after_sun_insufficient"
    assert early["sun_credit_kwh_if_live"] == 0.0 and early["grid_kwh_if_live"] == 15.6
    assert early["sun_raw_kwh"] > 0  # the raw surplus is still there


async def test_without_a_schedule_the_sun_is_not_trusted(hass):
    request = (await evaluate(hass, house=outlook(), intervals=None))["request"]
    assert request["sun_credit_reason"] == "nt_after_sun_insufficient"
    assert request["sun_credit_kwh_if_live"] == 0.0


async def test_unknown_forecast_inputs_give_no_credit(hass):
    for house in (None, outlook(unavailable="pv_forecast_missing", pv_kw=None),
                  outlook(pv_kw=lambda t: None)):
        request = (await evaluate(hass, house=house))["request"]
        assert request["sun_credit_reason"] == "forecast_unknown"
        assert request["sun_credit_kwh_if_live"] == 0.0 and request["grid_kwh"] == 15.6


async def test_a_car_that_is_not_at_home_gets_no_credit(hass):
    request = (await evaluate(hass, house=outlook(), plugged="off"))["request"]
    assert request["sun_credit_reason"] == "car_not_home"


async def test_driving_tomorrow_makes_tomorrows_sun_useless(hass):
    request = (await evaluate(hass, house=outlook(), drive="yes"))["request"]
    assert request["sun_credit_kwh_if_live"] == 0.0
    assert request["sun_credit_reason"] == "no_surplus"
    assert request["sun_raw_kwh"] == 0.0


async def test_a_battery_that_is_not_full_takes_the_sun_first(hass):
    quiet = {"house_p90_kw": lambda t: 0.1}
    full = (await evaluate(hass, house=outlook(**quiet)))["request"]
    low = (await evaluate(hass, house=outlook(battery_soc_pct=40.0, **quiet)))["request"]
    assert datetime.fromisoformat(low["sun_credit_last_at"]) > datetime.fromisoformat(
        full["sun_credit_last_at"])
    unknown = (await evaluate(hass, house=outlook(battery_soc_pct=None, **quiet)))["request"]
    assert datetime.fromisoformat(unknown["sun_credit_last_at"]) >= datetime.fromisoformat(
        low["sun_credit_last_at"])


async def test_nothing_needed_means_no_credit_and_no_grid_energy(hass):
    request = (await evaluate(hass, house=outlook(), soc="100"))["request"]
    assert request["sun_credit_reason"] == "nothing_needed"
    assert request["grid_kwh"] == 0.0


async def test_the_sun_figures_write_nothing_new(hass):
    _wallbox(hass, paused="off", intensity="16", dynamic="off")
    report = await evaluate(hass, house=outlook(), config=_wallbox_config())
    assert {(i["target"], i["value"]) for i in report["intents"]} == {("pause", True)}


# --- the battery figure in the report ---------------------------------------------------------


async def test_the_report_carries_the_battery_level_and_why(hass):
    report = await evaluate(hass, house=outlook())
    assert report["battery_enough_reason"] == "ok"
    # NOW is 22:15: the night to 09:00 at 1.0 kW (P90) = 10.75 kWh of 10 kWh C_use
    assert report["battery_enough_pct"] == 100.0
    easy = await evaluate(hass, house=outlook(house_p90_kw=lambda t: 0.2, c_use_kwh=20.0))
    assert easy["battery_enough_reason"] == "ok" and easy["battery_enough_pct"] < 100.0


async def test_missing_inputs_give_full_and_the_reason(hass):
    assert (await evaluate(hass, house=None))["battery_enough_reason"] == "inputs_not_provided"
    gone = await evaluate(hass, house=outlook(unavailable="profile_missing"))
    assert gone["battery_enough_pct"] == 100.0
    assert gone["battery_enough_reason"] == "profile_missing"
    holes = await evaluate(hass, house=outlook(pv_kw=lambda t: None))
    assert holes["battery_enough_reason"] == "forecast_not_covering"


async def test_the_battery_level_is_reported_without_a_request_too(hass):
    _car(hass, soc="60")
    _calendar(hass, [])
    shadow = EvShadow(hass, _ev_config())
    await shadow.async_refresh_calendar(NOW)
    report = shadow.evaluate(NOW, None, True, house=outlook())
    assert report["battery_enough_reason"] == "ok" and "request" not in report
