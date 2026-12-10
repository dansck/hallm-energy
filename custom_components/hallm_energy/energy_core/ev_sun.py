"""Is there sun worth waiting for, and how much of the car's energy could it bring? Pure looks
at the coming days.

For every local day the surplus is the corrected PV production minus the expected house load; only
the stretches where that surplus reaches the wallbox minimum count, because below it the wallbox
cannot be fed from the sun alone. The first day with enough such energy is the first opportunity
to charge from the sun.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

STEP = timedelta(minutes=15)
# The PV forecast has one corrected value per step and no quantiles, so the part of it that
# is counted on is a flat share: the rest is the allowance for a worse day than forecast.
SUN_HAIRCUT = 0.7


def first_sun_day(
    pv_kw: Callable[[datetime], float | None],
    house_kw: Callable[[datetime], float | None],
    *,
    start: datetime,
    days: int,
    tz: tzinfo,
    min_surplus_kw: float,
    min_kwh: float,
    skip_days: Collection[int] = (),
) -> tuple[int | None, float, bool]:
    """`(day, kwh, covered)`: the first local day (0 = today, counted from `start`) whose surplus
    energy reaches `min_kwh`, that energy, and whether the forecast and the profile covered every
    step of the span. `None` for the day when no day qualifies; an uncovered span only ever
    lowers the result, so a missing forecast never makes the sun look better. Days in `skip_days`
    are not counted: the car is known to be away on them."""
    start_local = start.astimezone(tz)
    today = start_local.date()
    end = (start_local.replace(hour=0, minute=0, second=0, microsecond=0)
           + timedelta(days=days + 1)).astimezone(start.tzinfo)
    per_day: dict[int, float] = {}
    covered = True
    t = start
    while t < end:
        pv, house = pv_kw(t), house_kw(t)
        if pv is None or house is None:
            covered = False
        else:
            surplus = pv - house
            if surplus >= min_surplus_kw:
                day = (t.astimezone(tz).date() - today).days
                per_day[day] = per_day.get(day, 0.0) + surplus * STEP.total_seconds() / 3600.0
        t += STEP
    for day in sorted(per_day):
        if day not in skip_days and per_day[day] >= min_kwh:
            return day, per_day[day], covered
    return None, 0.0, covered


@dataclass(frozen=True)
class HouseOutlook:
    """What the battery and sun figures are computed from. `unavailable` names why they cannot be
    (no usable forecast, profile or battery parameters); the other fields are then not used."""

    tz: tzinfo
    pv_kw: Callable[[datetime], float | None] | None = None
    house_p50_kw: Callable[[datetime], float | None] | None = None
    house_p90_kw: Callable[[datetime], float | None] | None = None
    battery_soc_pct: float | None = None
    reserve_pct: float = 0.0
    c_use_kwh: float = 0.0
    eta_c: float = 1.0
    eta_d: float = 1.0
    e_err_morning_kwh: float = 0.0
    unavailable: str | None = None


@dataclass(frozen=True)
class SunToDeadline:
    """`raw_kwh`: the surplus over the house load (P90) before any haircut, battery or wallbox
    limit, on the days the car is home. `credit_kwh`: what could reach the car after the haircut,
    the house battery and the wallbox limits, never more than the energy needed.
    `last_credit_end`: the end of the last step that adds to the credit. `covered`: whether the
    forecast and the profile covered every step (an uncovered step counts as nothing)."""

    raw_kwh: float
    credit_kwh: float
    last_credit_end: datetime | None
    covered: bool


def sun_to_deadline(
    pv_kw: Callable[[datetime], float | None],
    house_p90_kw: Callable[[datetime], float | None],
    *,
    now: datetime,
    deadline_at: datetime,
    tz: tzinfo,
    energy_needed_kwh: float,
    max_power_kw: float,
    min_power_kw: float,
    battery_soc_pct: float | None,
    battery_enough_pct: float,
    reserve_pct: float,
    c_use_kwh: float,
    eta_c: float,
    eta_d: float,
    skip_days: Collection[int] = (),
    haircut: float = SUN_HAIRCUT,
) -> SunToDeadline:
    """Walks from `now` to the deadline in steps. The surplus of a step is the PV production
    times `haircut` minus the house load (P90). The house battery is fed first, up to
    `battery_enough_pct` (it also drains in steps with a deficit, down to the reserve); only
    what is left goes to the car, and only when it reaches `min_power_kw` (below it the wallbox
    cannot run from the sun), limited to `max_power_kw`. A step without a forecast or profile
    value counts as nothing. Days in `skip_days` (0 = today) are those the car is away: the
    battery still follows them, the car gets nothing. An unknown battery level is taken as
    empty, so the battery takes the surplus until it is full before the car gets any."""
    if c_use_kwh <= 0 or eta_c <= 0 or eta_d <= 0 or energy_needed_kwh <= 0:
        return SunToDeadline(0.0, 0.0, None, covered=energy_needed_kwh <= 0)
    raw = credit = 0.0
    last: datetime | None = None
    covered = True
    hours = STEP.total_seconds() / 3600.0
    floor_kwh = reserve_pct / 100.0 * c_use_kwh
    enough_kwh = max(battery_enough_pct, reserve_pct) / 100.0 * c_use_kwh
    soc_kwh = (battery_soc_pct if battery_soc_pct is not None else 0.0) / 100.0 * c_use_kwh
    today = now.astimezone(tz).date()
    t = now
    while t < deadline_at:
        pv, house = pv_kw(t), house_p90_kw(t)
        if pv is None or house is None:
            covered = False
            t += STEP
            continue
        day = (t.astimezone(tz).date() - today).days
        if pv - house > 0 and day not in skip_days:
            raw += (pv - house) * hours
        net = pv * haircut - house
        if net < 0:
            soc_kwh = max(min(soc_kwh, floor_kwh), soc_kwh + net * hours / eta_d)
        else:
            to_battery = min(net, max(0.0, enough_kwh - soc_kwh) / (eta_c * hours))
            soc_kwh += to_battery * hours * eta_c
            rest = net - to_battery
            if rest >= min_power_kw and day not in skip_days and credit < energy_needed_kwh:
                credit = min(energy_needed_kwh, credit + min(rest, max_power_kw) * hours)
                last = min(t + STEP, deadline_at)
        t += STEP
    return SunToDeadline(raw, credit, last, covered)
