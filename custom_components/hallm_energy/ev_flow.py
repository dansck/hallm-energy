"""EV charging state, report only: reads the car and wallbox entities and the requests calendar,
runs the pure state decision and keeps the result in memory. It never writes anything.

Not decided here (reported as unavailable): battery assist, which depends on inverter behaviour
that has not been verified, and charging from surplus unless `ev_pv_charge_live` is on; the
minimum dwell time of a state."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .config import EnergyConfig
from .energy_core.battery_enough import FULL_PCT, battery_enough_pct
from .energy_core.ev import (
    EvRequest,
    NtWindow,
    ceil10,
    deadline_feasibility,
    desired_car_limit_pct,
    driving_before_window,
    effective_ev_target_pct,
    ev_state,
    ev_state_unknown_soc,
    latest_nt_window,
    mobility_floor_needed,
    next_request,
    plan_topup,
    target_hold,
    topup_deferred,
    unreadable_request,
)
from .energy_core.ev_plan import (
    MIN_POWER_KW,
    MODE_TO_CT,
    MODE_TO_LOAD,
    TariffFacts,
    WallboxFacts,
    grid_charge_gate,
    plan_ev_intents,
)
from .energy_core.ev_pv import (
    available_for_ev_kw,
    next_phase,
    plan_pv_intents,
    surplus_enough,
)
from .energy_core.ev_sun import SUN_HAIRCUT, HouseOutlook, sun_to_deadline
from .energy_core.phase_guard import SOFT_START_A, STALE_S, TRIP_A
from .ev_executor import RESTART_HOLD
from .guard_flow import read_phases
from .inputs import Interval, offpeak_hours_between

_LOGGER = logging.getLogger(__name__)
_GRID_STATES = ("mobility_floor", "routine", "deadline")

CALENDAR_REFRESH = timedelta(minutes=5)
CALENDAR_HORIZON = timedelta(days=14)
CALENDAR_TIMEOUT_S = 10.0
SOC_UNUSABLE_AFTER = timedelta(hours=24)
CLOCK_SKEW = timedelta(minutes=5)  # a reading from the future beyond this is not believed
ASSIST_WINDOW_H = 3.0
TOPUP_MARGIN_H = 1.0  # the final top-up ends about this long before the departure
GRID_CHARGE_EV_CAP_A = 12.0  # the wallbox ceiling while the house battery charges from the grid
LIMIT_LEAD_H = 0.25  # the car limit goes up this long before the top-up has to start
# A sun credit shortens the plan only together with charging from the surplus being carried out,
# so the switch is the `ev_pv_charge_live` option; this is the default of that option.
SUN_CREDIT_LIVE = False
WALLBOX_POWER_STALE_S = 120.0  # an older wallbox power reading is not believed


def _iso_windows(window: NtWindow) -> list[dict[str, str]]:
    return [{"start": a.isoformat(), "end": b.isoformat()} for a, b in window.segments]


def _topup_plan(deadline_at: datetime, now: datetime, target: float, hours_needed: float,
                topup_wanted: bool, cfg: EnergyConfig,
                tariff: Callable[[datetime | None], TariffFacts] | None,
                window: NtWindow | None = None) -> dict[str, Any]:
    """The planned top-up window of a request, from the same formulas that decide the deferral
    and the car limit. Without a deferral there is no planned time, only the reason. With an
    off-peak plan (`window` has segments) the time comes from the latest off-peak stretches before
    the deadline; otherwise from the tariff-blind formula, and `planned_window_reason` says why."""
    plan = plan_topup(now=now, deadline_at=deadline_at, hours_needed=hours_needed,
                      margin_h=TOPUP_MARGIN_H, lead_h=LIMIT_LEAD_H)
    if not topup_wanted:
        limit = target > cfg.ev_default_target_pct and hours_needed > 0
        return {"planned_start": None, "planned_end": None, "planned_windows": None,
                "planned_reason": "target_reached" if hours_needed <= 0 else "no_deferral",
                "car_limit_raise_at": plan.limit_raise_at.isoformat() if limit else None}
    reason = "window_not_evaluated" if window is None else window.reason
    if window is not None and window.segments:
        start, end = window.start, window.end
        raise_at = start - timedelta(hours=LIMIT_LEAD_H)
        return {
            "planned_start": start.isoformat(), "planned_end": end.isoformat(),
            "planned_windows": _iso_windows(window), "planned_window_reason": reason,
            "planned_reason": "running_late" if start <= now else "deferred",
            "planned_in_peak_hours": round(window.short_h, 1),
            "car_limit_raise_at": raise_at.isoformat()}
    out: dict[str, Any] = {
        "planned_start": plan.start.isoformat(), "planned_end": plan.end.isoformat(),
        "planned_windows": None, "planned_window_reason": reason,
        "planned_reason": "running_late" if plan.running_late else "deferred",
        "car_limit_raise_at": plan.limit_raise_at.isoformat()}
    if tariff is not None:
        at_end, at_start = tariff(plan.end), tariff(plan.start)
        if (at_end.covered and at_end.nt_hours_to_deadline is not None
                and at_start.nt_hours_to_deadline is not None):
            window_h = (plan.end - plan.start).total_seconds() / 3600.0
            off = at_end.nt_hours_to_deadline - at_start.nt_hours_to_deadline
            out["planned_in_peak_hours"] = round(max(0.0, window_h - off), 1)
    if window is not None and window.reason == "nt_insufficient":
        out["planned_in_peak_hours"] = round(window.short_h, 1)
    return out


def _house_figures(house: HouseOutlook | None, now: datetime) -> tuple[float, str]:
    """The battery level from which the house battery carries the night, and why it is 100."""
    if house is None:
        return FULL_PCT, "inputs_not_provided"
    if house.unavailable is not None:
        return FULL_PCT, house.unavailable
    assert house.pv_kw and house.house_p50_kw and house.house_p90_kw
    return battery_enough_pct(
        now=now, tz=house.tz, pv_kw=house.pv_kw, house_p50_kw=house.house_p50_kw,
        house_p90_kw=house.house_p90_kw, reserve_pct=house.reserve_pct,
        c_use_kwh=house.c_use_kwh, eta_d=house.eta_d, e_err_morning_kwh=house.e_err_morning_kwh)


def _sun_figures(
    *, house: HouseOutlook | None, enough_pct: float, now: datetime, deadline_at: datetime,
    energy_kwh: float, hours_needed: float, max_power_kw: float, connected: bool,
    drive_tomorrow: str, intervals: tuple[Interval, ...] | None, live: bool = SUN_CREDIT_LIVE,
) -> dict[str, Any]:
    """What the sun could bring to a request before its deadline; it shortens the plan only when
    `live` (charging from the surplus is carried out), otherwise it is reported only. The credit
    counts only when the off-peak time between the end of the
    sunny stretch and the deadline (less the margin) could charge the whole energy on its own, so
    a sun that does not come can never leave the car short."""
    out: dict[str, Any] = {
        "sun_haircut": SUN_HAIRCUT, "sun_raw_kwh": 0.0, "sun_credit_kwh": 0.0,
        "sun_credit_kwh_if_live": 0.0, "sun_credit_last_at": None, "sun_credit_reason": None,
        "sun_forecast_covers_span": None, "grid_kwh": round(energy_kwh, 1),
        "grid_kwh_if_live": round(energy_kwh, 1)}
    if energy_kwh <= 0:
        out["sun_credit_reason"] = "nothing_needed"
        return out
    if house is None or house.unavailable is not None:
        out["sun_credit_reason"] = "forecast_unknown"
        return out
    if not connected:
        out["sun_credit_reason"] = "car_not_home"
        return out
    assert house.pv_kw and house.house_p90_kw
    days = (deadline_at.astimezone(house.tz).date() - now.astimezone(house.tz).date()).days
    skip = {d for d in range(days + 1) if not driving_before_window(d, drive_tomorrow)[0]}
    sun = sun_to_deadline(
        house.pv_kw, house.house_p90_kw, now=now, deadline_at=deadline_at, tz=house.tz,
        energy_needed_kwh=energy_kwh, max_power_kw=max_power_kw, min_power_kw=MIN_POWER_KW,
        battery_soc_pct=house.battery_soc_pct, battery_enough_pct=enough_pct,
        reserve_pct=house.reserve_pct, c_use_kwh=house.c_use_kwh, eta_c=house.eta_c,
        eta_d=house.eta_d, skip_days=skip)
    out["sun_raw_kwh"] = round(sun.raw_kwh, 1)
    out["sun_forecast_covers_span"] = sun.covered
    if sun.credit_kwh <= 0 or sun.last_credit_end is None:
        out["sun_credit_reason"] = "no_surplus" if sun.covered else "forecast_unknown"
        return out
    off_h, _ = offpeak_hours_between(
        intervals, sun.last_credit_end, deadline_at - timedelta(hours=TOPUP_MARGIN_H))
    if off_h is None or off_h < hours_needed:
        out["sun_credit_reason"] = "nt_after_sun_insufficient"
        return out
    out["sun_credit_kwh_if_live"] = round(sun.credit_kwh, 1)
    out["grid_kwh_if_live"] = round(max(0.0, energy_kwh - sun.credit_kwh), 1)
    out["sun_credit_last_at"] = sun.last_credit_end.isoformat()
    if not live:
        out["sun_credit_reason"] = "not_live"
        return out
    out["sun_credit_kwh"] = out["sun_credit_kwh_if_live"]
    out["grid_kwh"] = out["grid_kwh_if_live"]
    out["sun_credit_reason"] = "credited"
    return out


def _event_start(raw: Any) -> datetime | None:
    if isinstance(raw, dict):
        raw = raw.get("dateTime") or raw.get("date")
    if not isinstance(raw, str):
        return None
    try:
        if len(raw) == 10:
            return dt_util.as_utc(dt_util.start_of_local_day(date.fromisoformat(raw)))
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt_util.as_utc(parsed if parsed.tzinfo else parsed.replace(
        tzinfo=dt_util.get_default_time_zone()))


class EvShadow:
    def __init__(self, hass: HomeAssistant, config: EnergyConfig) -> None:
        self.hass, self.config = hass, config
        self._events: list[tuple[datetime, str, datetime | None]] = []
        self._fetched_at: datetime | None = None
        self._calendar_error: str | None = None
        self._target_held = False  # the target was reached and the level has not dropped enough
        self._pv_b_wanted = False  # phase B of surplus charging was wanted at the last look
        self._surplus_since: datetime | None = None  # the available power has been enough since
        self._floor_hold_pct: float | None = None  # the slot floors are asked to be this high

    @property
    def enabled(self) -> bool:
        return bool(self.config.ev_soc_entity and self.config.ev_connected_entity)

    @property
    def pv_live(self) -> bool:
        """Charging from the surplus is on and there is a wallbox to carry it out with."""
        cfg = self.config
        return bool(cfg.ev_pv_charge_live and cfg.ev_wallbox_pause_entity)

    @property
    def floor_request_pct(self) -> float | None:
        """The level every slot floor has to be held at while the car draws from the house battery
        (phase B), `None` when nothing is asked of the floors."""
        return self._floor_hold_pct if self.pv_live and self.config.manage_floors else None

    async def async_refresh_calendar(self, now: datetime) -> None:
        """At most every few minutes. A failed read keeps the last good events and is reported."""
        entity = self.config.ev_calendar_entity
        if entity is None or (self._fetched_at is not None
                              and now - self._fetched_at < CALENDAR_REFRESH):
            return
        self._fetched_at = now
        try:
            async with asyncio.timeout(CALENDAR_TIMEOUT_S):
                response = await self.hass.services.async_call(
                    "calendar", "get_events",
                    {"entity_id": entity, "start_date_time": now.isoformat(),
                     "duration": {"days": CALENDAR_HORIZON.days}},
                    blocking=True, return_response=True)
            raw = (response or {}).get(entity, {}).get("events", [])
            events = []
            for item in raw:
                start = _event_start(item.get("start"))
                if start is not None:
                    events.append((start, str(item.get("summary") or ""),
                                   _event_start(item.get("end"))))
            self._events, self._calendar_error = events, None
        except Exception as exc:  # the report must never stop anything else
            self._calendar_error = repr(exc)
            _LOGGER.warning("EV calendar not read: %s", exc)

    def _number(self, entity: str | None) -> tuple[float | None, datetime | None]:
        state = self.hass.states.get(entity) if entity else None
        if state is None:
            return None, None
        seen = max(state.last_updated, getattr(state, "last_reported", state.last_updated))
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None, seen
        return (value, seen) if math.isfinite(value) else (None, seen)

    def _wallbox_facts(self) -> WallboxFacts:
        cfg, states = self.config, self.hass.states

        def flag(entity: str | None) -> bool | None:
            state = states.get(entity) if entity else None
            if state is None or state.state not in ("on", "off"):
                return None
            return state.state == "on"

        mode = None
        if cfg.ev_deye_mode_entity:
            state = states.get(cfg.ev_deye_mode_entity)
            if state is not None and state.state in (MODE_TO_LOAD, MODE_TO_CT):
                mode = state.state
        return WallboxFacts(
            deye_mode=mode, deye_mode_managed=bool(cfg.ev_deye_mode_entity),
            paused=flag(cfg.ev_wallbox_pause_entity),
            intensity_a=self._number(cfg.ev_wallbox_intensity_entity)[0],
            max_intensity_a=self._number(cfg.ev_wallbox_max_intensity_entity)[0],
            dynamic_on=flag(cfg.ev_wallbox_dynamic_entity))

    def _wallbox_power_w(self, now: datetime) -> float | None:
        """What the wallbox draws, in W; unknown when missing, unreadable, stale or in a unit that
        is neither W nor kW."""
        entity = self.config.ev_wallbox_power_entity
        state = self.hass.states.get(entity) if entity else None
        value, seen = self._number(entity)
        if state is None or value is None or seen is None:
            return None
        if not -CLOCK_SKEW <= now - seen <= timedelta(seconds=WALLBOX_POWER_STALE_S):
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit == "kW":
            return value * 1000.0
        return value if unit == "W" else None

    def _pcc_w(self, now: datetime, guard: dict | None) -> float | None:
        """The net power at the point of common coupling, W, positive = import: the sum of the
        phase powers. Unknown when the guard has no fresh measurement or a phase is missing."""
        if guard is None or guard.get("stale"):
            return None
        reading = read_phases(self.hass, self.config)
        if (reading.measured_at is None or not reading.powers_w
                or (now - reading.measured_at).total_seconds() > STALE_S
                or any(p is None or not math.isfinite(p) for p in reading.powers_w)):
            return None
        return sum(reading.powers_w)

    def _floors_in_place(self, level_pct: float) -> bool:
        """Every slot floor reads at least `level_pct`."""
        entities = self.config.slot_capacity_entities
        values = [self._number(e)[0] for e in entities]
        return bool(entities) and all(v is not None and v >= level_pct - 0.5 for v in values)

    def _pv_idle(self, facts: WallboxFacts) -> None:
        """No surplus charging is planned right now: the memory of the phases starts over, and the
        slot floors are released once the car is paused or the inverter is back in "to load"."""
        self._pv_b_wanted = False
        self._surplus_since = None
        self._release_floor_hold(facts)

    def _release_floor_hold(self, facts: WallboxFacts) -> None:
        if self._floor_hold_pct is not None and (
                facts.paused is True or facts.deye_mode == MODE_TO_LOAD):
            self._floor_hold_pct = None

    def _pv_plan(self, now: datetime, *, facts: WallboxFacts, cap_a: float | None,
                 guard: dict | None, house: HouseOutlook | None, enough_pct: float,
                 enough_reason: str, floors_live: bool, grid_charging: bool):
        """The intents of charging from the surplus and the report block that says why. The house
        battery comes first (phase A: only what would be exported); above its enough level the car
        may also draw from it, down to that level (phase B), when the floors can hold it there."""
        cfg = self.config
        available = available_for_ev_kw(self._wallbox_power_w(now), self._pcc_w(now, guard))
        if surplus_enough(available):
            self._surplus_since = self._surplus_since or now
        else:
            self._surplus_since = None
        held = self._surplus_since is not None and now - self._surplus_since >= RESTART_HOLD
        soc = house.battery_soc_pct if house is not None and house.unavailable is None else None
        enough = enough_pct if enough_reason == "ok" else None
        managed = floors_live and cfg.manage_floors
        phase, wanted = next_phase(
            self._pv_b_wanted, running=facts.paused is False, soc_pct=soc, enough_pct=enough,
            floors_managed=managed,
            floors_in_place=enough is not None and self._floors_in_place(enough))
        self._pv_b_wanted = wanted
        if wanted:
            self._floor_hold_pct = enough
        else:
            self._release_floor_hold(facts)
        intents, withheld, why = plan_pv_intents(
            facts, cap_a=cap_a, phase=phase, available_kw=available, grid_busy=grid_charging,
            surplus_held=held)
        block = {"live": True, "phase": phase,
                 "available_kw": None if available is None else round(available, 2),
                 "reason": why}
        return intents, withheld, block

    def _max_power_kw(self, guard: dict | None) -> float:
        """The power the wallbox can deliver in the hours to come: the configured maximum, scaled
        down by the guard ceiling (more hours needed, so the estimate errs on the cautious side).
        Fresh guard data only. A charging car is judged by its ceiling; one that is paused will
        start at the soft-start current whatever the ceiling is now, so that is what counts."""
        cfg = self.config
        if guard is None or guard.get("stale") or cfg.guard_ev_cap_a <= 0:
            return cfg.ev_max_power_kw
        pause = self.hass.states.get(cfg.ev_wallbox_pause_entity) \
            if cfg.ev_wallbox_pause_entity else None
        if pause is not None and pause.state == "off":
            cap = max(guard["ev_current_cap_a"], 0.0)
        else:
            cap = SOFT_START_A
        return cfg.ev_max_power_kw * min(1.0, cap / cfg.guard_ev_cap_a)

    def _soc(self, now: datetime, report: dict[str, Any]) -> tuple[float | None, str | None]:
        """The battery level and why it cannot be used. It is an input to calculations only: an
        unusable level never authorises or stops charging."""
        cfg = self.config
        soc, seen = self._number(cfg.ev_soc_entity)
        if soc is None:
            return None, "soc_unavailable"
        if not 0.0 <= soc <= 100.0:
            return None, "soc_invalid"
        if cfg.ev_soc_updated_entity:  # the car's own reading time, not the Home Assistant report
            stamp = self.hass.states.get(cfg.ev_soc_updated_entity)
            seen = dt_util.parse_datetime(stamp.state) if stamp is not None else None
            if seen is None:
                return None, "soc_time_unknown"
            seen = dt_util.as_utc(seen)
        age = now - seen
        report["soc_pct"], report["soc_age_min"] = soc, int(age.total_seconds() // 60)
        if age < -CLOCK_SKEW:
            return None, "soc_time_invalid"
        if age > SOC_UNUSABLE_AFTER:
            return None, "soc_stale"
        return soc, None

    def evaluate(self, now: datetime, guard: dict | None, grid_present: bool | None,
                 force: bool = False,
                 tariff: Callable[[datetime | None], TariffFacts] | None = None,
                 sun: tuple[int | None, float, bool] | None = None,
                 drive_tomorrow: str = "unknown",
                 grid_charging: bool = False,
                 nt_intervals: tuple[Interval, ...] | None = None,
                 house: HouseOutlook | None = None,
                 floors_live: bool = False
                 ) -> dict[str, Any] | None:
        """`None` when the EV report is not configured."""
        cfg = self.config
        if not self.enabled:
            return None
        report: dict[str, Any] = {
            "state": None, "reason": None, "calendar_error": self._calendar_error,
            "not_evaluated": (["battery_assist"] if self.pv_live
                              else ["pv_charge", "battery_assist"]),
        }
        soc, soc_reason = self._soc(now, report)
        report["soc_reason"] = soc_reason
        enough_pct, enough_reason = _house_figures(house, now)
        report["battery_enough_pct"], report["battery_enough_reason"] = enough_pct, enough_reason

        plugged = self.hass.states.get(cfg.ev_connected_entity)
        home = True
        if cfg.ev_tracker_entity:
            tracker = self.hass.states.get(cfg.ev_tracker_entity)
            home = tracker is not None and tracker.state == "home"
        connected = plugged is not None and plugged.state == "on" and home
        report["connected_at_home"] = connected

        request: EvRequest | None = next_request(self._events, now)
        # A running event is an open window, not a deadline: charge to its target at once, but
        # only in the off-peak tariff (routine charging), until the window ends.
        running: EvRequest | None = None
        if request is not None and request.window_start is not None:
            running, request = request, None
        unreadable = unreadable_request(self._events, now)
        report["unparsed_ev_event"] = None if unreadable is None else {
            "reason": "unparsed_ev_event", "title": unreadable[1],
            "start": unreadable[0].isoformat()}
        target = effective_ev_target_pct(
            now=now,
            explicit_target_pct=None if request is None else request.target_pct,
            deadline_at=None if request is None else request.deadline_at,
            calendar_target_pct=None if running is None else running.target_pct,
            default_target_pct=cfg.ev_default_target_pct)
        curtailed = bool(guard and guard.get("ev_paused")) or grid_present is False
        sun_day = None if sun is None else sun[0]
        report["drive_tomorrow"] = drive_tomorrow
        floor_min, trip_days = cfg.ev_mobility_min_pct, 1.0
        if sun_day is not None:
            usable, days, relaxed = driving_before_window(sun_day, drive_tomorrow)
            if not usable:
                sun_day = None  # the car is away at midday: the sun does not help
            else:
                trip_days = float(days)
                if relaxed:  # the owner stays at home: the car may wait down to the minimum
                    floor_min = cfg.ev_absolute_min_pct
        if sun is not None:
            report["sun"] = {"first_window_day": sun[0], "window_kwh": round(sun[1], 1),
                             "forecast_covers_span": sun[2]}
        floor_needed = False
        if soc is None:
            decision = ev_state_unknown_soc(
                connected_at_home=connected, effective_target_pct=target, curtailed=curtailed,
                deadline_active=request is not None, force_charge=force)
            if decision is None:
                report["reason"] = soc_reason
                return report
        else:
            floor_needed = mobility_floor_needed(
                soc_pct=soc, mobility_min_pct=floor_min,
                trip_pct_per_day=cfg.ev_daily_trip_pct, days=trip_days)
            self._target_held = target_hold(self._target_held, soc_pct=soc, target_pct=target)
            report["target_held"] = self._target_held
            decision = ev_state(
                connected_at_home=connected,
                effective_target_pct=target,
                soc_pct=soc,
                curtailed=curtailed,
                deadline_active=request is not None,
                deadline_at=None if request is None else request.deadline_at,
                now=now,
                ev_assist_h=ASSIST_WINDOW_H,
                battery_assist_eligible=False,
                mobility_floor_needed=floor_needed,
                pv_charge_eligible=self.pv_live and sun_day is not None,
                # sun is coming: wait for it (an open window charges at once in off-peak)
                deferred_eligible=sun_day is not None and running is None,
                force_charge=force,
                routine_charge=True,  # otherwise hold the level from off-peak
                target_held=self._target_held)
        report["state"] = decision.state
        report["effective_target_pct"] = decision.effective_target_pct
        # the car's climate control only keeps the wallbox from being paused while the car sits
        # plugged in at home with its target reached; it never starts or lengthens a charge
        climate_active = False
        if cfg.ev_climate_entity:
            climate = self.hass.states.get(cfg.ev_climate_entity)
            climate_active = climate is not None and climate.state not in (
                "off", "unavailable", "unknown")
        climate_hold = bool(
            climate_active and connected and decision.state == "idle"
            and soc is not None and soc >= target)
        report["climate_active"], report["climate_hold"] = climate_active, climate_hold
        report["force_requested"] = force
        if decision.state == "force_charge":
            cap = guard["ev_current_cap_a"] if guard else cfg.guard_ev_cap_a
            report |= {"tariff_ignored": True, "power": "max", "max_current_a": cap}
        hours_needed, energy_kwh = None, 0.0
        if running is not None:
            report["request"] = {
                "title": running.title, "target_pct": target,
                "window": {"start": running.window_start.isoformat(),
                           "end": running.deadline_at.isoformat()}}
        if request is not None:
            report["request"] = {
                "title": request.title, "deadline_at": request.deadline_at.isoformat(),
                "target_pct": target}
            if soc is not None:
                energy, hours, feasible = deadline_feasibility(
                    now=now, deadline_at=request.deadline_at, soc_pct=soc,
                    target_pct=target, ac_kwh_per_pct=cfg.ev_ac_kwh_per_pct,
                    max_power_kw=self._max_power_kw(guard))
                hours_needed, energy_kwh = hours, energy
                report["request"] |= {
                    "energy_needed_kwh": round(energy, 1),
                    "hours_needed_at_max": round(hours, 1), "feasible": feasible}
        hours_to_deadline = None if request is None else max(
            0.0, (request.deadline_at - now).total_seconds() / 3600.0)
        sun_figures: dict[str, Any] | None = None
        if (request is not None and soc is not None and hours_needed is not None
                and math.isfinite(hours_needed)):
            sun_figures = _sun_figures(
                house=house, enough_pct=enough_pct, now=now, deadline_at=request.deadline_at,
                energy_kwh=energy_kwh, hours_needed=hours_needed,
                max_power_kw=self._max_power_kw(guard), connected=connected,
                drive_tomorrow=drive_tomorrow, intervals=nt_intervals, live=self.pv_live)
        # What the grid has to charge: the energy less the credited sun (nothing is credited
        # unless surplus charging is live), as time at full power. Planned the same way as the
        # whole energy would be; every cycle starts again from the real level, so a sun that does
        # not come moves the start of the grid charge earlier, always inside the off-peak time.
        credit_kwh = 0.0 if sun_figures is None else sun_figures["sun_credit_kwh"]
        plan_hours = hours_needed
        sun_wait = False  # the credited sun covers everything: the grid has nothing to charge
        if credit_kwh > 0 and hours_needed is not None and energy_kwh > 0:
            plan_hours = hours_needed * max(0.0, energy_kwh - credit_kwh) / energy_kwh
            sun_wait = plan_hours <= 1e-9
        legacy_wanted = bool(
            request is not None and soc is not None and target > cfg.ev_default_target_pct
            and soc >= cfg.ev_default_target_pct and plan_hours is not None
            and hours_to_deadline is not None)
        window: NtWindow | None = None
        if (request is not None and soc is not None and plan_hours is not None
                and math.isfinite(plan_hours) and plan_hours > 0):
            window = latest_nt_window(
                intervals=nt_intervals, now=now, deadline_at=request.deadline_at,
                hours_needed=plan_hours, margin_h=TOPUP_MARGIN_H)
        planned = window is not None and bool(window.segments)
        # With an off-peak plan every request above the mobility floor waits for its latest
        # off-peak stretches, whatever its target; without one only a request above the hold
        # level waits, as before. Below the mobility floor the car charges at once.
        topup_wanted = legacy_wanted or (
            planned and soc is not None and not floor_needed)
        defer_topup = False
        if topup_wanted:
            old_deferred = topup_deferred(
                hours_to_deadline=hours_to_deadline, hours_needed=plan_hours,
                margin_h=TOPUP_MARGIN_H)
            if planned:
                inside = any(a <= now < b for a, b in window.segments)
                if window.reason == "ok":
                    defer_topup = not inside
                else:  # too little off-peak time: use it when it comes, peak waits as before
                    defer_topup = not inside and old_deferred
            else:
                defer_topup = old_deferred
        if sun_wait and not floor_needed:
            defer_topup = True  # below the mobility minimum the car still charges at once
        report["car_limit_desired"] = desired_car_limit_pct(
            hold_pct=cfg.ev_default_target_pct,
            request_target_pct=None if request is None else target,
            hours_to_deadline=hours_to_deadline, hours_needed=plan_hours,
            margin_h=TOPUP_MARGIN_H, lead_h=LIMIT_LEAD_H)
        if (report["car_limit_desired"] is None and credit_kwh > 0
                and target > cfg.ev_default_target_pct):
            # the sun is counted on to charge above the hold level: the limit on the car has to
            # be up before the sunny stretch, not only when the grid top-up starts
            report["car_limit_desired"] = ceil10(target)
        if (report["car_limit_desired"] is None and topup_wanted and planned
                and target > cfg.ev_default_target_pct
                and now >= window.start - timedelta(hours=LIMIT_LEAD_H)):
            # the car limit must be up before the first off-peak stretch of the plan, which can
            # lie before the tariff-blind start
            report["car_limit_desired"] = ceil10(target)
        if (running is not None and report["car_limit_desired"] is None
                and target > cfg.ev_default_target_pct):
            report["car_limit_desired"] = ceil10(target)  # the car must not stop at its own limit
        if cfg.ev_limit_entity:
            limit_now = self._number(cfg.ev_limit_entity)[0]
            report["car_limit"] = {"desired": report["car_limit_desired"], "current": limit_now}
        facts_tariff = None
        if tariff is not None:
            facts_tariff = tariff(None if request is None else request.deadline_at)
            report["tariff"] = {
                "nt_now": facts_tariff.nt_now,
                "nt_hours_to_deadline": None if facts_tariff.nt_hours_to_deadline is None
                else round(facts_tariff.nt_hours_to_deadline, 1),
                "schedule_covers_deadline": facts_tariff.covered}
        if request is not None and hours_needed is not None and math.isfinite(hours_needed):
            report["request"] |= _topup_plan(
                request.deadline_at, now, target, plan_hours, topup_wanted, cfg, tariff,
                window)
            if sun_wait:  # nothing to plan on the grid: the sun is counted on for all of it
                for key in ("planned_window_reason", "planned_in_peak_hours"):
                    report["request"].pop(key, None)
                report["request"] |= {"planned_start": None, "planned_end": None,
                                      "planned_windows": None, "planned_reason": "sun_credit"}
            if sun_figures is not None:
                report["request"] |= sun_figures
        if decision.state in ("mobility_floor", "routine", "deadline"):
            allowed, why = grid_charge_gate(
                decision.state, tariff=facts_tariff, hours_needed=plan_hours,
                allow_peak_for_deadline=cfg.ev_deadline_allow_peak, defer_topup=defer_topup)
            report["grid_charge"] = {"allowed": allowed, "reason": why}
            if allowed:
                # charging from the grid must not drain the house battery
                report["deye_mode_required"] = "to load"
        if cfg.ev_wallbox_pause_entity:
            facts = self._wallbox_facts()
            if guard is not None:
                # measurements gone stale: no raising of the load, so the ceiling is unknown
                cap_a = None if guard.get("stale") else guard["ev_current_cap_a"]
                if cap_a is not None and (guard.get("import_a") or 0.0) > TRIP_A:
                    # over the trip level the load may only go down, never up
                    now_a = [v for v in (facts.intensity_a, facts.max_intensity_a)
                             if v is not None]
                    cap_a = min([cap_a, *now_a]) if now_a else None
            else:  # a configured guard that has not reported leaves the ceiling unknown
                cap_a = None if cfg.phase_current_entities else cfg.guard_ev_cap_a
            if grid_charging and cap_a is not None:
                cap_a = min(cap_a, GRID_CHARGE_EV_CAP_A)  # both loads share the main breaker
            gate = report.get("grid_charge")
            pv_overlay = self.pv_live and (
                decision.state in ("deferred", "pv_charge")
                or (decision.state in _GRID_STATES and gate is not None
                    and gate["allowed"] is False))
            if pv_overlay:
                # no charging from the grid right now: the car may take the surplus instead
                intents, withheld, report["pv_charge"] = self._pv_plan(
                    now, facts=facts, cap_a=cap_a, guard=guard, house=house,
                    enough_pct=enough_pct, enough_reason=enough_reason,
                    floors_live=floors_live, grid_charging=grid_charging)
            else:
                if self.pv_live:
                    self._pv_idle(facts)
                    report["pv_charge"] = {"live": True, "phase": None, "available_kw": None,
                                           "reason": "not_applicable"}
                intents, withheld = plan_ev_intents(
                    decision.state, wallbox=facts, cap_a=cap_a, tariff=facts_tariff,
                    hours_needed=plan_hours,
                    allow_peak_for_deadline=cfg.ev_deadline_allow_peak,
                    defer_topup=defer_topup, climate_hold=climate_hold)
            report["wallbox"] = {
                "paused": facts.paused, "intensity_a": facts.intensity_a,
                "max_intensity_a": facts.max_intensity_a, "dynamic_on": facts.dynamic_on,
                "deye_mode": facts.deye_mode,
                "min_power_kw": round(MIN_POWER_KW, 2)}
            report["intents"] = [
                {"target": i.target, "value": i.value, "reason": i.reason, "phase": i.phase}
                for i in intents]
            report["intents_withheld"] = withheld
        return report
