"""EV charging state: one state per moment, chosen by a fixed priority order.

Pure functions only. The state is a decision, never a write: the caller decides what to do with
it. Conditions that depend on live inverter behaviour (battery assist, charging from surplus)
arrive as ready-made eligibility flags, so this module never claims they were verified.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

EvState = Literal[
    "away",
    "idle",
    "routine",
    "force_charge",
    "deferred",
    "pv_charge",
    "mobility_floor",
    "deadline",
    "battery_assist",
    "curtailed",
]

RESTART_BELOW_TARGET_PCT = 3.0  # after the target was reached, a new session needs this drop
REQUEST_MIN_TARGET_PCT = 20.0
REQUEST_MAX_TARGET_PCT = 100.0
_FULL_WORDS = ("plno", "plne", "full", "max")
_REQUEST_RE = re.compile(
    r"^\s*ev(?:\s*(?P<arg>\d+(?:[.,]\d+)?|" + "|".join(_FULL_WORDS) + r"))?\s*%?\s*$",
    re.IGNORECASE)
# `EV` as a standalone prefix followed by exactly one value-like token (`EV 150`, `EV abc`,
# `EV100x`): meant as a request, but not readable. `EVA` or `EV charger servis` do not match.
_UNREADABLE_RE = re.compile(r"^\s*ev(?:\s+\S+|\d\S*)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class EvRequest:
    """A charge request: be at `target_pct` (None = the default target) by `deadline_at`."""

    deadline_at: datetime
    target_pct: float | None
    title: str
    window_start: datetime | None = None  # set when the event is running: the window is open


@dataclass(frozen=True)
class EvDecision:
    state: EvState
    effective_target_pct: float


def parse_request_title(title: str) -> tuple[bool, float | None]:
    """`(is_request, target)` from an event title: `EV 80`, `EV80`, `EV 80 %`, `EV 80,5`,
    `EV plno` / `EVfull` (= 100), `EV` alone (default target, `None`); case does not matter.
    Anything else is not a request. A number outside 20-100 makes the title not a request:
    nothing is guessed."""
    match = _REQUEST_RE.match(title or "")
    if match is None:
        return False, None
    arg = match.group("arg")
    if arg is None:
        return True, None
    if arg.lower() in _FULL_WORDS:
        return True, REQUEST_MAX_TARGET_PCT
    value = float(arg.replace(",", "."))
    if not REQUEST_MIN_TARGET_PCT <= value <= REQUEST_MAX_TARGET_PCT:
        return False, None
    return True, value


def _event_parts(event: tuple) -> tuple[datetime, str, datetime | None]:
    start, title, *rest = event
    return start, title, (rest[0] if rest else None)


def next_request(events: Iterable[tuple], now: datetime) -> EvRequest | None:
    """The request with the nearest deadline. `events` are `(start, title)` or
    `(start, title, end)`. A future event has its start as the deadline; an event that is running
    (`start <= now < end`) is an open window with its end as the deadline: the car is to be full
    by then, whenever it gets plugged in. A point event (no end, or end not after start) is
    never a window."""
    best: EvRequest | None = None
    for event in events:
        start, title, end = _event_parts(event)
        is_request, target = parse_request_title(title)
        if not is_request:
            continue
        if start > now:
            candidate = EvRequest(start, target, title.strip())
        elif end is not None and end > start and end > now:
            candidate = EvRequest(end, target, title.strip(), window_start=start)
        else:
            continue
        if best is None or candidate.deadline_at < best.deadline_at:
            best = candidate
    return best


def unreadable_request(events: Iterable[tuple], now: datetime
                       ) -> tuple[datetime, str] | None:
    """The nearest future event that looks like an EV request but cannot be read, so it can be
    reported instead of silently ignored."""
    best: tuple[datetime, str] | None = None
    for event in events:
        start, title, _ = _event_parts(event)
        if start <= now or parse_request_title(title)[0] or not _UNREADABLE_RE.match(title or ""):
            continue
        if best is None or start < best[0]:
            best = (start, title.strip())
    return best


def effective_ev_target_pct(
    *,
    now: datetime,
    explicit_target_pct: float | None,
    deadline_at: datetime | None,
    calendar_target_pct: float | None,
    default_target_pct: float,
) -> float:
    """The target of a valid request (a future deadline with a set target, or a calendar
    target), otherwise the default. "Done" is judged against this, not always against 80 %."""
    if deadline_at is not None and deadline_at > now and explicit_target_pct is not None:
        return explicit_target_pct
    if calendar_target_pct is not None:
        return calendar_target_pct
    return default_target_pct


def target_hold(
    previous: bool, *, soc_pct: float | None, target_pct: float,
    margin_pct: float = RESTART_BELOW_TARGET_PCT,
) -> bool:
    """Whether the target was reached and the level has not yet dropped by `margin_pct` below it.

    Set when the level is at the target, released when it falls below `target_pct - margin_pct`
    (a session then runs up to the target again), otherwise unchanged. The level is only an input:
    an unknown one changes nothing."""
    if soc_pct is None or not math.isfinite(soc_pct):
        return previous
    if soc_pct >= target_pct:
        return True
    if soc_pct < target_pct - margin_pct:
        return False
    return previous


def ceil10(value: float) -> float:
    """The car's charge limit moves in steps of ten percent."""
    return float(math.ceil(value / 10.0 - 1e-9) * 10)


def topup_ahead_h(hours_needed: float, margin_h: float) -> float:
    """How long before the deadline the final top-up has to start: its duration plus the margin."""
    return hours_needed + margin_h


def topup_deferred(*, hours_to_deadline: float, hours_needed: float, margin_h: float) -> bool:
    """Whether the top-up still has time to wait (it starts later than now)."""
    return hours_to_deadline > topup_ahead_h(hours_needed, margin_h)


@dataclass(frozen=True)
class TopupPlan:
    """When the final top-up above the hold level runs and when the car limit has to be raised.
    `running_late`: the start has already passed, so the charge runs from `now`."""

    start: datetime
    end: datetime
    limit_raise_at: datetime
    running_late: bool


def plan_topup(*, now: datetime, deadline_at: datetime, hours_needed: float, margin_h: float,
               lead_h: float) -> TopupPlan:
    """The schedule implied by `topup_deferred` and `desired_car_limit_pct`: it starts
    `topup_ahead_h` before the deadline and the limit goes up `lead_h` before that."""
    start = deadline_at - timedelta(hours=topup_ahead_h(hours_needed, margin_h))
    late = not topup_deferred(
        hours_to_deadline=max(0.0, (deadline_at - now).total_seconds() / 3600.0),
        hours_needed=hours_needed, margin_h=margin_h)
    begin = now if late else start
    return TopupPlan(begin, begin + timedelta(hours=hours_needed),
                     start - timedelta(hours=lead_h), late)


NtInterval = tuple[datetime, datetime, bool]  # start, end, off-peak
NtWindowReason = Literal["ok", "nt_insufficient", "schedule_unknown", "schedule_not_covering",
                         "no_time_left"]


@dataclass(frozen=True)
class NtWindow:
    """The off-peak stretches a top-up is planned into, chronological and merged.

    `short_h` is the energy time the off-peak stretches before the deadline could not cover
    (zero when `reason` is `ok`). Without usable stretches (`schedule_unknown`,
    `schedule_not_covering`, `no_time_left`) there are no segments and the caller falls back to
    the tariff-blind plan."""

    segments: tuple[tuple[datetime, datetime], ...]
    short_h: float
    reason: NtWindowReason

    @property
    def start(self) -> datetime | None:
        return self.segments[0][0] if self.segments else None

    @property
    def end(self) -> datetime | None:
        return self.segments[-1][1] if self.segments else None


def _nt_at(intervals: Sequence[NtInterval], at: datetime) -> bool | None:
    found = {nt for start, end, nt in intervals if start <= at < end}
    return found.pop() if len(found) == 1 else None


def latest_nt_window(*, intervals: Sequence[NtInterval] | None, now: datetime,
                     deadline_at: datetime, hours_needed: float, margin_h: float) -> NtWindow:
    """The latest off-peak time that holds `hours_needed` of charging before `deadline_at`,
    leaving `margin_h` before the deadline, found by walking back from the deadline.

    Peak stretches are skipped, so a deadline inside high tariff plans into the off-peak time
    before it, and split off-peak blocks give several segments. A stretch the schedule does not
    cover is unknown, never off-peak: when the walk meets one before the energy is placed, the
    result is `schedule_not_covering` and nothing is claimed. Too little off-peak time between
    `now` and the deadline gives all of it with `short_h` > 0."""
    if not intervals:
        return NtWindow((), 0.0, "schedule_unknown")
    end = deadline_at - timedelta(hours=margin_h)
    if end <= now:
        return NtWindow((), 0.0, "no_time_left")
    points = sorted({now, end} | {t for a, b, _ in intervals for t in (a, b) if now < t < end})
    remaining = max(0.0, hours_needed)
    taken: list[tuple[datetime, datetime]] = []
    for hi, lo in zip(reversed(points[1:]), reversed(points[:-1]), strict=True):
        if remaining <= 0:
            break
        nt = _nt_at(intervals, lo + (hi - lo) / 2)
        if nt is None:
            return NtWindow((), 0.0, "schedule_not_covering")
        if not nt:
            continue
        length_h = (hi - lo).total_seconds() / 3600.0
        use = min(length_h, remaining)
        taken.append((hi - timedelta(hours=use), hi))
        remaining -= use
    merged: list[tuple[datetime, datetime]] = []
    for a, b in reversed(taken):
        if merged and merged[-1][1] == a:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    short = max(0.0, remaining)
    return NtWindow(tuple(merged), short, "nt_insufficient" if short > 1e-9 else "ok")


def desired_car_limit_pct(
    *,
    hold_pct: float,
    request_target_pct: float | None,
    hours_to_deadline: float | None,
    hours_needed: float | None,
    margin_h: float,
    lead_h: float,
) -> float | None:
    """The limit that has to be set on the car, or `None` when nothing has to be done.

    Only a request above the hold level needs it: the limit is raised shortly before the final
    top-up has to start (the cloud takes a while to apply it). It is never lowered again: the car
    puts itself back to its default when a charge is finished, and a charge that must stop earlier
    is stopped by pausing the wallbox (the car cannot be set below 50 %). A request whose energy is
    unknown raises it when the deadline is near, so the car can never stop below what was asked."""
    if request_target_pct is None or request_target_pct <= hold_pct or hours_to_deadline is None:
        return None
    ahead = topup_ahead_h(hours_needed if hours_needed is not None else 6.0, margin_h) + lead_h
    return ceil10(request_target_pct) if hours_to_deadline <= ahead else None


DRIVE_ANSWERS = ("unknown", "yes", "no")


def driving_before_window(sun_day: int, drive_tomorrow: str) -> tuple[bool, int, bool]:
    """`(usable, trip_days, relaxed)` for a window of sun on local day `sun_day` (0 = today).

    The sun only helps when the car is at home at midday. Whether the owner drives to work
    tomorrow is something only the owner knows: `no` (home office) makes tomorrow's sun usable and
    lets the car wait down to the absolute minimum (`relaxed`); `unknown` keeps tomorrow's window
    open but plans for a commute before it; `yes` means the car is away, so tomorrow's window
    is not usable. Further days are planned with the commutes in between."""
    if sun_day <= 0:
        return True, 0, drive_tomorrow == "no"
    if sun_day == 1:
        if drive_tomorrow == "yes":
            return False, 0, False
        return True, (0 if drive_tomorrow == "no" else 1), drive_tomorrow == "no"
    trip_days = sun_day - 1 - (1 if drive_tomorrow == "no" else 0)
    return True, trip_days, drive_tomorrow == "no"


def mobility_floor_needed(
    *, soc_pct: float, mobility_min_pct: float, trip_pct_per_day: float, days: float = 1.0
) -> bool:
    """The car must keep the protective minimum plus the usual trips until the next
    opportunity to charge (`days` ahead). Below that, routine charging may not wait."""
    return soc_pct < mobility_min_pct + trip_pct_per_day * days


def deadline_feasibility(
    *,
    now: datetime,
    deadline_at: datetime,
    soc_pct: float,
    target_pct: float,
    ac_kwh_per_pct: float,
    max_power_kw: float,
) -> tuple[float, float, bool]:
    """`(energy_needed_ac_kwh, hours_needed_at_max_power, feasible)` for reaching the target at
    the deadline when charging at full power from now on. `ac_kwh_per_pct` is the energy the
    wallbox delivers per percent of battery level (measured, so it already includes the charging
    losses and the real usable capacity). Zero when the target is reached."""
    missing_pct = max(0.0, target_pct - soc_pct)
    energy_kwh = missing_pct * ac_kwh_per_pct
    hours_needed = energy_kwh / max_power_kw if max_power_kw > 0 else float("inf")
    hours_left = max(0.0, (deadline_at - now).total_seconds() / 3600.0)
    return energy_kwh, hours_needed, hours_needed <= hours_left


def ev_state_unknown_soc(
    *,
    connected_at_home: bool,
    effective_target_pct: float,
    curtailed: bool,
    deadline_active: bool,
    force_charge: bool,
) -> EvDecision | None:
    """The battery level is only an input to calculations (target reached, energy needed); it is
    never a reason to charge or to stop. Without it the states that do not depend on it still
    hold: away, curtailed, a forced charge and a request with a deadline. Everything else needs
    the level, so there is no decision (`None`) and nothing is changed."""
    if not connected_at_home:
        return EvDecision("away", effective_target_pct)
    if curtailed:
        return EvDecision("curtailed", effective_target_pct)
    if force_charge:
        return EvDecision("force_charge", effective_target_pct)
    if deadline_active:
        return EvDecision("deadline", effective_target_pct)
    return None


def ev_state(
    *,
    connected_at_home: bool,
    effective_target_pct: float,
    soc_pct: float,
    curtailed: bool,
    deadline_active: bool,
    deadline_at: datetime | None,
    now: datetime,
    ev_assist_h: float,
    battery_assist_eligible: bool,
    mobility_floor_needed: bool,
    pv_charge_eligible: bool,
    deferred_eligible: bool,
    force_charge: bool = False,
    routine_charge: bool = False,
    target_held: bool = False,
) -> EvDecision:
    """Priority order: curtailed, a forced charge, deadline / battery assist, mobility floor,
    charging from surplus, deferred, idle; away when the car is not connected at home.

    A deadline needs an unmet target, which this function checks itself rather than trusting
    `deadline_active`: a finished request must not hold battery assist forever. Battery assist
    also needs the deadline to be in the future and within `ev_assist_h`: an expired deadline
    never justifies discharging the house battery. A reached target blocks every charging state
    regardless of the eligibility flags. A forced charge (a person's explicit wish: charge now,
    whatever the tariff, at full power) outranks everything except the protections (`curtailed`)
    and stops once the target is reached. The minimum dwell time of a state is the caller's
    business (hysteresis on top of this decision). `target_held` (see `target_hold`) keeps routine
    charging idle after a reached target until the level has dropped a little; a deadline and a
    forced charge are judged against the real target and ignore it."""
    if not connected_at_home:
        return EvDecision("away", effective_target_pct)
    if curtailed:
        return EvDecision("curtailed", effective_target_pct)
    target_reached = soc_pct >= effective_target_pct
    if force_charge and not target_reached:
        return EvDecision("force_charge", effective_target_pct)
    if deadline_active and not target_reached:
        assist_window = (
            battery_assist_eligible
            and deadline_at is not None
            and now < deadline_at <= now + timedelta(hours=ev_assist_h)
        )
        if assist_window:
            return EvDecision("battery_assist", effective_target_pct)
        return EvDecision("deadline", effective_target_pct)
    if mobility_floor_needed:
        return EvDecision("mobility_floor", effective_target_pct)
    if target_reached or target_held:
        return EvDecision("idle", effective_target_pct)
    if pv_charge_eligible:
        return EvDecision("pv_charge", effective_target_pct)
    if deferred_eligible:
        return EvDecision("deferred", effective_target_pct)
    if routine_charge:  # no point waiting for sun that is not coming: hold the level
        return EvDecision("routine", effective_target_pct)
    return EvDecision("deferred", effective_target_pct)
