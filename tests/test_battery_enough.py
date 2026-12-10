"""The battery level from which the house battery carries the night."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.hallm_energy.energy_core.battery_enough import (
    FULL_PCT,
    battery_enough_pct,
)

DAY = datetime(2026, 10, 28, tzinfo=UTC)
PARAMS = {"reserve_pct": 20.0, "c_use_kwh": 20.0, "eta_d": 0.9, "e_err_morning_kwh": 1.0}


def at(hour: float) -> datetime:
    return DAY + timedelta(hours=hour)


def sunny(t):  # 3 kW between 07:00 and 17:00, every day
    return 3.0 if 7 <= t.hour < 17 else 0.0


def call(now, *, pv=sunny, p50=lambda t: 0.6, p90=lambda t: 0.8, **over):
    return battery_enough_pct(now=now, tz=UTC, pv_kw=pv, house_p50_kw=p50, house_p90_kw=p90,
                              **{**PARAMS, **over})


def test_the_evening_level_covers_the_night_up_to_the_first_sun_of_tomorrow():
    # 18:00 to 07:00 is 13 h at 0.8 kW = 10.4 kWh; 100 x 10.4 / (0.9 x 20) = 57.8 -> 60;
    # plus the 20 % reserve and 5 % for the morning error (1 kWh of 20)
    assert call(at(18)) == (85.0, "ok")


def test_a_night_with_less_load_needs_less():
    low, _ = call(at(18), p90=lambda t: 0.4)  # 5.2 kWh -> 28.9 -> 30
    assert low == 55.0


def test_the_level_never_goes_below_the_reserve_and_the_error_allowance():
    zero, why = call(at(18), p90=lambda t: 0.0)
    assert (zero, why) == (25.0, "ok")


def test_the_level_is_capped_at_full():
    level, why = call(at(18), p90=lambda t: 2.0)
    assert (level, why) == (FULL_PCT, "ok")


def test_sun_that_covers_part_of_the_load_is_subtracted_step_by_step():
    def pv(t):
        return 0.5 if 7 <= t.hour < 8 else sunny(t)  # 07:00 is below the P50 load

    level, why = call(at(18), pv=pv)
    assert why == "ok" and level == 85.0  # one more hour of 0.3 kW is under the 5 % step


def test_the_whole_stretch_to_tomorrows_sun_counts_also_when_asked_in_the_small_hours():
    # 03:00: the rest of today's night, today's evening and tonight, up to 07:00 tomorrow
    level, why = call(at(3))
    assert why == "ok" and level == 100.0  # 4 + 7 + 7 = 18 h at 0.8 kW -> well above full
    day_only, _ = call(at(3), p90=lambda t: 0.2)  # 3.6 kWh -> 20 -> 20 + 20 + 5
    assert day_only == 45.0


def test_an_unknown_forecast_gives_full_and_says_why():
    assert call(at(18), pv=lambda t: None) == (FULL_PCT, "forecast_not_covering")


def test_a_forecast_that_stops_before_tomorrows_sun_gives_full():
    def pv(t):
        return None if t >= at(30) else sunny(t)  # nothing known from 06:00 tomorrow

    assert call(at(18), pv=pv) == (FULL_PCT, "forecast_not_covering")


def test_an_unknown_profile_gives_full_and_says_why():
    assert call(at(18), p90=lambda t: None) == (FULL_PCT, "profile_not_covering")
    assert call(at(18), p50=lambda t: None) == (FULL_PCT, "profile_not_covering")


def test_no_sun_tomorrow_gives_full():
    assert call(at(18), pv=lambda t: 0.0) == (FULL_PCT, "no_sun_tomorrow")
    assert call(at(18), pv=lambda t: 0.5, p50=lambda t: 0.6) == (FULL_PCT, "no_sun_tomorrow")


def test_unusable_parameters_give_full():
    assert call(at(18), c_use_kwh=0.0) == (FULL_PCT, "invalid_parameters")
    assert call(at(18), eta_d=0.0) == (FULL_PCT, "invalid_parameters")
    assert call(at(18), eta_d=1.2) == (FULL_PCT, "invalid_parameters")
