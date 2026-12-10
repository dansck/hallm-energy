"""When is the house battery full enough to be left alone? A pure look at the night ahead.

The level is the one from which the battery alone carries the house, with a reserve, through
the stretch without enough sun, up to the first step of tomorrow where the corrected PV production
reaches the expected house load. Above it, sun surplus has no better use at home than the car.
Anything unknown gives 100 (the battery comes first) and says why; it never lowers the level.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime, timedelta, tzinfo

STEP = timedelta(minutes=15)
REGISTER_STEP_PCT = 5.0
FULL_PCT = 100.0


def _ceil5(value: float) -> float:
    return math.ceil(value / REGISTER_STEP_PCT - 1e-9) * REGISTER_STEP_PCT


def _local_day_end(t: datetime, tz: tzinfo) -> datetime:
    local = t.astimezone(tz)
    return datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=tz)


def battery_enough_pct(
    *, now: datetime, tz: tzinfo,
    pv_kw: Callable[[datetime], float | None],
    house_p50_kw: Callable[[datetime], float | None],
    house_p90_kw: Callable[[datetime], float | None],
    reserve_pct: float, c_use_kwh: float, eta_d: float, e_err_morning_kwh: float,
) -> tuple[float, str]:
    """`(level_pct, reason)`: `reserve + ceil5(100 x E / (eta_d x C_use)) + e_err_morning`,
    rounded up to the register step and capped at 100. `E` is the house load (P90) that the PV
    forecast does not cover, summed over every step from now to the first step of tomorrow
    (local) where the PV production reaches the house load (P50). The reason is `ok`, or why
    100 was returned: `invalid_parameters`, `forecast_not_covering`, `profile_not_covering`,
    `no_sun_tomorrow`."""
    if c_use_kwh <= 0 or not 0 < eta_d <= 1:
        return FULL_PCT, "invalid_parameters"
    tomorrow = _local_day_end(now, tz)
    end = _local_day_end(tomorrow, tz)
    t = now.replace(second=0, microsecond=0)
    t -= timedelta(minutes=t.minute % 15)
    if t < now:
        t += STEP
    energy_kwh = 0.0
    while t < end:
        pv, p50, p90 = pv_kw(t), house_p50_kw(t), house_p90_kw(t)
        if pv is None:
            return FULL_PCT, "forecast_not_covering"
        if p50 is None or p90 is None:
            return FULL_PCT, "profile_not_covering"
        if t >= tomorrow and pv >= p50:
            extra = _ceil5(100.0 * energy_kwh / (eta_d * c_use_kwh)) if energy_kwh > 0 else 0.0
            err_pct = 100.0 * max(0.0, e_err_morning_kwh) / c_use_kwh
            return min(FULL_PCT, _ceil5(reserve_pct + extra + err_pct)), "ok"
        energy_kwh += max(0.0, p90 - pv) * STEP.total_seconds() / 3600.0
        t += STEP
    return FULL_PCT, "no_sun_tomorrow"
