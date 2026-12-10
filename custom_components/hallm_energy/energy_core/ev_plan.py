"""What the wallbox should be told, given the EV state: a plan, never a write.

The wallbox cannot charge below `MIN_CURRENT_A` (6 A, about 4.1 kW on three phases). Its own
dynamic modulation follows the surplus but keeps at least that minimum, so it does not stop when
the surplus is smaller: it draws the rest from the grid or the battery. A plan that wants "surplus
only" therefore has to pause the wallbox itself, and a plan that wants full power has to switch the
dynamic modulation off. Only intents that differ from the present wallbox state are returned.

Charging from the grid is allowed by the tariff gate: routine charging (mobility floor) only in
off-peak; a deadline in off-peak, and in peak only when the off-peak time left before the deadline
is not enough and the owner allows it. An unknown tariff never opens the gate.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

MIN_CURRENT_A = 6.0
PHASES = 3
VOLTAGE_V = 230.0
MIN_POWER_KW = PHASES * VOLTAGE_V * MIN_CURRENT_A / 1000.0  # 4.14 kW

MODE_TO_LOAD = "Zero export to load"  # the house battery covers the backup output only
MODE_TO_CT = "Zero export to CT"  # the house battery also covers what the grid side draws

IntentTarget = Literal["pause", "intensity", "max_intensity", "dynamic", "deye_mode"]
IntentPhase = Literal["protect", "prepare", "enable", "restore"]
_UNPLANNED = ("battery_assist", "pv_charge")
_GRID_STATES = ("mobility_floor", "routine", "deadline")


@dataclass(frozen=True)
class TariffFacts:
    """`nt_now`: off-peak right now (`None` = unknown). `nt_hours_to_deadline`: off-peak hours
    between now and the deadline, `covered`: whether the schedule reaches the deadline (when it
    does not, the figure is only a lower bound)."""

    nt_now: bool | None = None
    nt_hours_to_deadline: float | None = None
    covered: bool = False


def grid_charge_gate(
    state: str,
    *,
    tariff: TariffFacts | None,
    hours_needed: float | None,
    allow_peak_for_deadline: bool,
    defer_topup: bool = False,
) -> tuple[bool | None, str]:
    """`(allowed, reason)` for charging from the grid in this state; `allowed` is `None` when
    the tariff is not known well enough to say."""
    if defer_topup:
        return False, "top-up above the hold level waits until shortly before departure"
    if tariff is None or tariff.nt_now is None:
        return None, "tariff unknown"
    if tariff.nt_now:
        return True, "off-peak"
    if state in ("mobility_floor", "routine"):
        return False, "peak: routine charging waits for off-peak"
    if not allow_peak_for_deadline:
        return False, "peak: the owner does not allow peak charging for a deadline"
    if hours_needed is None or tariff.nt_hours_to_deadline is None:
        return None, "deadline energy or off-peak time unknown"
    if tariff.nt_hours_to_deadline >= hours_needed:
        return False, "peak: the off-peak time before the deadline is enough"
    if not tariff.covered:
        return None, "the schedule does not reach the deadline"
    return True, "peak: the off-peak time before the deadline is not enough"


@dataclass(frozen=True)
class WallboxFacts:
    paused: bool | None = None
    intensity_a: float | None = None
    max_intensity_a: float | None = None
    dynamic_on: bool | None = None
    deye_mode: str | None = None  # one of the two modes above; `None` = unknown or another mode
    deye_mode_managed: bool = False  # the inverter mode is part of the plan


@dataclass(frozen=True)
class EvIntent:
    """One step of a plan. The tuple order is the order to carry it out in: `protect` steps
    (pausing) first, then `prepare` (mode, ceiling, current), then `enable` (un-pausing) last."""

    target: IntentTarget
    value: bool | float | str
    reason: str
    phase: IntentPhase = "prepare"


def _restore(wallbox: WallboxFacts) -> tuple[EvIntent, ...]:
    """Back to the house battery covering the grid side, once the car has stopped drawing."""
    if wallbox.deye_mode_managed and wallbox.deye_mode == MODE_TO_LOAD:
        return (EvIntent("deye_mode", MODE_TO_CT, "the car is not charging from the grid",
                         "restore"),)
    return ()


def _pause(wallbox: WallboxFacts, reason: str) -> tuple[tuple[EvIntent, ...], str | None]:
    pause = ()
    if wallbox.paused is not True:  # unknown counts as not paused
        pause = (EvIntent("pause", True, reason, "protect"),)
    return pause + _restore(wallbox), None


def _full_power(
    wallbox: WallboxFacts, limit_a: int
) -> tuple[tuple[EvIntent, ...], str | None]:
    """Full power up to the ceiling in force. Everything that decides how much the wallbox may
    draw has to be known before it is un-paused: an unknown field never lets it through."""
    if None in (wallbox.paused, wallbox.intensity_a, wallbox.max_intensity_a, wallbox.dynamic_on):
        return (), "wallbox state incomplete"
    steps: list[EvIntent] = []
    if wallbox.deye_mode_managed:
        if wallbox.deye_mode is None:
            return (), "inverter mode unknown"
        if wallbox.deye_mode == MODE_TO_CT:
            steps.append(EvIntent(
                "deye_mode", MODE_TO_LOAD,
                "charging from the grid must not drain the house battery"))
    current_a, ceiling_a = wallbox.intensity_a, wallbox.max_intensity_a
    # nothing may exceed the new limit at any moment: lower first, then the modulation goes off
    # (it would release the old setting), then raise: the ceiling before the current
    if current_a > limit_a:
        steps.append(EvIntent("intensity", float(limit_a), "lower to the limit in force"))
    if ceiling_a > limit_a:
        steps.append(EvIntent("max_intensity", float(limit_a), "ceiling in force"))
    if wallbox.dynamic_on:
        steps.append(EvIntent(
            "dynamic", False, "full power: dynamic modulation would hold the minimum"))
    if ceiling_a < limit_a:
        steps.append(EvIntent("max_intensity", float(limit_a), "ceiling in force"))
    if current_a < limit_a:
        steps.append(EvIntent("intensity", float(limit_a), "full power"))
    if wallbox.paused:
        steps.append(EvIntent("pause", False, "forced charge", "enable"))
    return tuple(steps), None


def _charge(wallbox: WallboxFacts, cap_a: float | None):
    if cap_a is None or not math.isfinite(cap_a) or cap_a < 0:
        return (), "current ceiling unavailable"
    limit_a = math.floor(cap_a)
    if limit_a < MIN_CURRENT_A:
        return _pause(wallbox, "ceiling below the wallbox minimum: no charging power available")
    return _full_power(wallbox, limit_a)


def plan_ev_intents(
    state: str,
    *,
    wallbox: WallboxFacts,
    cap_a: float | None,
    tariff: TariffFacts | None = None,
    hours_needed: float | None = None,
    allow_peak_for_deadline: bool = True,
    defer_topup: bool = False,
    climate_hold: bool = False,
) -> tuple[tuple[EvIntent, ...], str | None]:
    """`(intents, withheld_reason)`. `cap_a` is the current ceiling in force (the phase guard's
    cap), `None` when it is not known. Charging is discrete: off, or between the wallbox minimum
    and the ceiling. A ceiling below the minimum means no charging power at all, so the plan is a
    pause; it is never raised to the minimum. An unknown or invalid ceiling never permits
    charging. A state whose plan depends on things not evaluated here (surplus, battery) gives
    no intents and says why. `climate_hold`: the car's climate control runs while the car is
    plugged in at home and its target is reached; an `idle` plan then does not pause the wallbox
    (the heating draws from it, not from the car battery) and un-pauses it when it is paused.
    It only affects `idle`: nothing else changes, and the car itself asks for no charge."""
    if state == "idle" and climate_hold:
        if wallbox.paused is True:
            return (EvIntent("pause", False, "idle: the car climate control needs the wallbox",
                             "enable"),), None
        return (), None
    if state == "away":
        # not at home, or not known to be: never trust that alone to say the car draws nothing, so
        # pause first; the inverter goes back only after the pause is confirmed
        return _pause(wallbox, "the car is not known to be at home")
    if state == "curtailed":
        return _pause(wallbox, "protection or grid outage")
    if state in ("idle", "deferred"):
        return _pause(wallbox, f"{state}: no charging wanted")
    if state in _UNPLANNED:
        return (), "surplus and battery are not evaluated yet"
    if state == "force_charge":
        return _charge(wallbox, cap_a)
    if state in _GRID_STATES:
        allowed, reason = grid_charge_gate(
            state, tariff=tariff, hours_needed=hours_needed,
            allow_peak_for_deadline=allow_peak_for_deadline, defer_topup=defer_topup)
        if allowed is None:
            return (), reason
        if not allowed:
            return _pause(wallbox, reason)
        return _charge(wallbox, cap_a)
    return (), f"unknown state {state}"
