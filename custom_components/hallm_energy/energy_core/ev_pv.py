"""Charging the car from the PV surplus: what the wallbox and the inverter should be told. Pure.

Phase A ("below enough"): the house battery comes first, so the car only gets what would
otherwise be exported (`available_for_ev_kw`). The inverter runs in "Zero export to load", the
wallbox's dynamic modulation is on, and the wallbox is paused whenever the available power is
below its minimum. A paused wallbox starts again only after the surplus has held for a while.

Phase B ("above enough"): the house battery holds the level it needs to carry the night. The
inverter then runs in "Zero export to CT" and the slot floors are held at that level, so the car
may also draw from the battery, but never below it. It is only used while the floors are
managed and in place, and the battery level and the enough level are both known; otherwise the
plan stays in phase A. Moving between the phases uses a margin on the battery level.

Anything unknown (surplus, ceiling, inverter mode) is read in the safe direction: pause.
"""

from __future__ import annotations

import math

from .ev_plan import (
    MIN_CURRENT_A,
    MIN_POWER_KW,
    MODE_TO_CT,
    MODE_TO_LOAD,
    EvIntent,
    WallboxFacts,
    _pause,
)

PHASE_A = "A"
PHASE_B = "B"
B_ENTER_MARGIN_PCT = 3.0  # phase B starts this far above the enough level ...
B_EXIT_MARGIN_PCT = 2.0  # ... and ends this far below it


def available_for_ev_kw(wallbox_w: float | None, pcc_w: float | None) -> float | None:
    """What the car could take without importing: the wallbox's own draw less the net import at the
    point of common coupling (positive = import), never below zero. A wallbox that draws nothing
    leaves just the export. `None` when either figure is unknown."""
    if wallbox_w is None or pcc_w is None:
        return None
    if not (math.isfinite(wallbox_w) and math.isfinite(pcc_w)):
        return None
    return max(0.0, wallbox_w - pcc_w) / 1000.0


def surplus_enough(available_kw: float | None) -> bool:
    return available_kw is not None and available_kw >= MIN_POWER_KW


def next_phase(
    wanted_before: bool, *, running: bool, soc_pct: float | None, enough_pct: float | None,
    floors_managed: bool, floors_in_place: bool,
) -> tuple[str, bool]:
    """`(phase, b_wanted)`. `b_wanted` is the hysteresis memory and also asks for the slot floors
    to be held at the enough level; the phase is B only once they are in place. Phase B needs a
    running car, managed floors and a known battery level and enough level."""
    wanted = False
    if running and floors_managed and soc_pct is not None and enough_pct is not None:
        threshold = enough_pct - B_EXIT_MARGIN_PCT if wanted_before else (
            enough_pct + B_ENTER_MARGIN_PCT)
        wanted = soc_pct >= threshold
    return (PHASE_B if wanted and floors_in_place else PHASE_A), wanted


def plan_pv_intents(
    wallbox: WallboxFacts, *, cap_a: float | None, phase: str, available_kw: float | None,
    grid_busy: bool, surplus_held: bool,
) -> tuple[tuple[EvIntent, ...], str | None, str]:
    """`(intents, withheld_reason, why)`. `why` is a short status for the report.

    Starting (paused wallbox): inverter mode, then lower what must come down, dynamic
    modulation on, raise the ceiling, un-pause last. A running wallbox is only corrected: a car in
    phase A whose inverter is not in "to load" is paused (the battery may be feeding it), phase B
    switches the inverter to "to CT". The current itself is left to the dynamic modulation."""
    if cap_a is None or not math.isfinite(cap_a) or cap_a < 0:
        return _pause(wallbox, "current ceiling unavailable")[0], None, "ceiling_unavailable"
    limit_a = math.floor(cap_a)
    if limit_a < MIN_CURRENT_A:
        return (_pause(wallbox, "ceiling below the wallbox minimum")[0], None,
                "ceiling_below_minimum")
    if grid_busy:
        return (_pause(wallbox, "the house battery is charging from the grid")[0], None,
                "grid_charging_busy")
    if available_kw is None:
        return _pause(wallbox, "surplus unknown")[0], None, "surplus_unknown"
    if not wallbox.deye_mode_managed or wallbox.deye_mode is None:
        return (_pause(wallbox, "inverter mode not under control")[0], None,
                "inverter_mode_unavailable")
    if available_kw < MIN_POWER_KW:
        return (_pause(wallbox, "available power below the wallbox minimum")[0], None,
                "below_minimum")
    if None in (wallbox.paused, wallbox.intensity_a, wallbox.max_intensity_a,
                wallbox.dynamic_on):
        return (), "wallbox state incomplete", "wallbox_state_incomplete"
    wanted_mode = MODE_TO_CT if phase == PHASE_B else MODE_TO_LOAD
    if not wallbox.paused and phase == PHASE_A and wallbox.deye_mode != MODE_TO_LOAD:
        return (_pause(wallbox, "the car is running without the inverter in \"to load\"")[0], None,
                "inverter_mode_wrong")
    if wallbox.paused and not surplus_held:
        return _pause(wallbox, "waiting for the surplus to hold")[0], None, "waiting_for_surplus"
    steps: list[EvIntent] = []
    if wallbox.deye_mode != wanted_mode:
        steps.append(EvIntent(
            "deye_mode", wanted_mode,
            "surplus charging: the house battery comes first" if phase == PHASE_A
            else "the house battery is above its enough level"))
    current_a, ceiling_a = wallbox.intensity_a, wallbox.max_intensity_a
    # a modulated current is left to the wallbox; a start (or a modulation that is off) begins at
    # the minimum, and nothing may be above the ceiling in force
    start_a = float(MIN_CURRENT_A) if wallbox.paused or not wallbox.dynamic_on else None
    target_a = float(limit_a) if start_a is None else min(float(limit_a), start_a)
    if current_a > target_a:
        steps.append(EvIntent("intensity", target_a, "lower to the start current or the limit"))
    if ceiling_a > limit_a:
        steps.append(EvIntent("max_intensity", float(limit_a), "ceiling in force"))
    if not wallbox.dynamic_on:
        steps.append(EvIntent("dynamic", True, "the wallbox follows the surplus"))
    if ceiling_a < limit_a:
        steps.append(EvIntent("max_intensity", float(limit_a), "ceiling in force"))
    if wallbox.paused:
        steps.append(EvIntent("pause", False, "surplus charging", "enable"))
    return tuple(steps), None, "charging_from_surplus" if not wallbox.paused else "starting"
