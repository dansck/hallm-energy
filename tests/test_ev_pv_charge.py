"""Charging the car from the PV surplus (`ev_pv_charge_live`): plan, phases, credit, floors."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.hallm_energy.config import ConfigInvalidError, EnergyConfig
from custom_components.hallm_energy.device_io import DeviceIO
from custom_components.hallm_energy.energy_core.ev_plan import (
    MIN_POWER_KW,
    MODE_TO_CT,
    MODE_TO_LOAD,
    TariffFacts,
    WallboxFacts,
)
from custom_components.hallm_energy.energy_core.ev_pv import (
    B_ENTER_MARGIN_PCT,
    B_EXIT_MARGIN_PCT,
    PHASE_A,
    PHASE_B,
    available_for_ev_kw,
    next_phase,
    plan_pv_intents,
)
from custom_components.hallm_energy.ev_executor import (
    MAX_UNPAUSES_PER_HOUR,
    RESTART_HOLD,
    EvExecutor,
)
from custom_components.hallm_energy.ev_flow import EvShadow
from custom_components.hallm_energy.executor import Gates
from custom_components.hallm_energy.floor_table import FloorContext, FloorParams, floor_plan
from tests.test_ev_executor import _step
from tests.test_ev_flow import (
    DYNAMIC,
    INTENSITY,
    MAXI,
    PAUSE,
    _calendar,
    _car,
    _ev_config,
    _wallbox,
)
from tests.test_ev_sun_credit import (
    DEADLINE_H,
    EARLY_NT_ONLY,
    LATE_NT,
    H,
    outlook,
)
from tests.test_executor import FakeInverter
from tests.test_inputs import CONFIG, NOW, OPTIONS

PWR, DEYE = "sensor.wb_power", "select.deye_mode"
CURRENTS = ("sensor.i_l1", "sensor.i_l2", "sensor.i_l3")
POWERS = ("sensor.p_l1", "sensor.p_l2", "sensor.p_l3")
SUN_TODAY = (0, 10.0, True)
GUARD = {"stale": False, "ev_current_cap_a": 16.0, "ev_paused": False, "import_a": 0.0}
LOW_NEED = {"house_p90_kw": lambda t: 0.2, "c_use_kwh": 20.0}  # the enough level is below 100


@pytest.fixture(autouse=True)
def _clock(freezer):
    freezer.move_to(NOW)
    return freezer


def pv_config(**over):
    args = {
        "ev_pv_charge_live": True, "ev_wallbox_pause_entity": PAUSE,
        "ev_wallbox_intensity_entity": INTENSITY, "ev_wallbox_max_intensity_entity": MAXI,
        "ev_wallbox_dynamic_entity": DYNAMIC, "ev_wallbox_power_entity": PWR,
        "ev_deye_mode_entity": DEYE, "phase_current_entities": CURRENTS,
        "phase_power_entities": POWERS, "manage_floors": True, "manage_ev": True}
    return _ev_config(**{**args, **over})


def scene(hass, *, soc="60", wallbox_w=0.0, pcc_w=-6000.0, paused="on", dynamic="off",
          intensity="16", maxi="16", deye=MODE_TO_CT, floors="20", unit="W", plugged="on",
          skip=()):
    """Everything the plan reads, stamped at the present (frozen) time; `skip` leaves some of the
    measurements as they were."""
    _car(hass, soc=soc, plugged=plugged)
    _wallbox(hass, paused=paused, intensity=intensity, maxi=maxi, dynamic=dynamic)
    hass.states.async_set(CONFIG.shadow_entity, "off")
    if PWR not in skip:
        hass.states.async_set(PWR, str(wallbox_w), {"unit_of_measurement": unit})
    for entity in POWERS:
        if entity not in skip:
            hass.states.async_set(entity, str(pcc_w / 3))
    for entity in CURRENTS:
        hass.states.async_set(entity, "5")
    hass.states.async_set(DEYE, deye)
    for entity in CONFIG.slot_capacity_entities:
        hass.states.async_set(entity, str(floors))


def look(shadow, *, guard=GUARD, house=None, grid_charging=False, floors_live=True,
         sun=SUN_TODAY, tariff=None):
    return shadow.evaluate(dt_util.utcnow(), guard, True, sun=sun, house=house,
                           grid_charging=grid_charging, floors_live=floors_live, tariff=tariff)


async def make(hass, config=None):
    _calendar(hass, [])
    shadow = EvShadow(hass, config or pv_config())
    await shadow.async_refresh_calendar(dt_util.utcnow())
    return shadow


def steps(report):
    return [(i["target"], i["value"]) for i in report["intents"]]


# --- the option -------------------------------------------------------------------------------


def test_the_option_is_off_by_default_and_must_be_a_boolean():
    assert EnergyConfig.from_options(OPTIONS).ev_pv_charge_live is False
    assert EnergyConfig.from_options({**OPTIONS, "ev_pv_charge_live": True}).ev_pv_charge_live
    for bad in ("yes", 1):
        with pytest.raises(ConfigInvalidError):
            EnergyConfig.from_options({**OPTIONS, "ev_pv_charge_live": bad})
    with pytest.raises(ConfigInvalidError):
        EnergyConfig.from_options({**OPTIONS, "ev_wallbox_power_entity": "switch.x"})
    cfg = EnergyConfig.from_options({**OPTIONS, "ev_wallbox_power_entity": PWR})
    assert cfg.ev_wallbox_power_entity == PWR


async def test_with_the_option_off_nothing_changes(hass):
    # the same scene, with and without the power sensor and the option: reports are identical
    scene(hass, paused="off", dynamic="on", wallbox_w=4500.0, pcc_w=0.0, deye=MODE_TO_LOAD)
    off = await make(hass, pv_config(ev_pv_charge_live=False))
    plain = await make(hass, pv_config(ev_pv_charge_live=False, ev_wallbox_power_entity=None))
    report = look(off, house=outlook())
    assert report == look(plain, house=outlook())
    assert report["state"] == "deferred"  # sun is coming: wait, as before
    assert report["not_evaluated"] == ["pv_charge", "battery_assist"]
    assert "pv_charge" not in report
    assert steps(report) == [("pause", True), ("deye_mode", MODE_TO_CT)]
    assert off.floor_request_pct is None


async def test_the_option_without_a_wallbox_changes_nothing_either(hass):
    scene(hass)
    shadow = await make(hass, _ev_config(ev_pv_charge_live=True))
    report = look(shadow, house=outlook())
    assert report["state"] == "deferred"
    assert report["not_evaluated"] == ["pv_charge", "battery_assist"]


# --- phase A ----------------------------------------------------------------------------------


async def test_available_power_is_the_export_that_would_go_to_the_grid():
    assert available_for_ev_kw(0.0, -6000.0) == 6.0  # a paused wallbox: just the export
    assert available_for_ev_kw(4500.0, 500.0) == 4.0  # it draws 4.5 kW and 0.5 kW is imported
    assert available_for_ev_kw(4500.0, 9000.0) == 0.0
    assert available_for_ev_kw(None, 0.0) is None and available_for_ev_kw(0.0, None) is None
    assert available_for_ev_kw(float("nan"), 0.0) is None


async def test_a_start_goes_inverter_then_current_then_dynamics_then_unpause(hass, _clock):
    scene(hass)
    shadow = await make(hass)
    first = look(shadow, house=outlook())
    assert first["state"] == "pv_charge" and first["not_evaluated"] == ["battery_assist"]
    assert first["pv_charge"] == {"live": True, "phase": PHASE_A, "available_kw": 6.0,
                                  "reason": "waiting_for_surplus"}
    assert steps(first) == []  # the surplus has not held for the restart hold yet
    _clock.tick(RESTART_HOLD)
    scene(hass)
    report = look(shadow, house=outlook())
    assert report["pv_charge"]["reason"] == "starting"
    assert steps(report) == [("deye_mode", MODE_TO_LOAD), ("intensity", 6.0),
                             ("dynamic", True), ("pause", False)]
    assert [i["phase"] for i in report["intents"]] == ["prepare"] * 3 + ["enable"]


async def test_a_start_with_the_inverter_and_modulation_in_place_is_just_the_unpause(hass, _clock):
    scene(hass, deye=MODE_TO_LOAD, dynamic="on", intensity="6")
    shadow = await make(hass)
    look(shadow, house=outlook())
    _clock.tick(RESTART_HOLD)
    scene(hass, deye=MODE_TO_LOAD, dynamic="on", intensity="6")
    assert steps(look(shadow, house=outlook())) == [("pause", False)]


async def test_a_surplus_below_the_minimum_never_starts(hass, _clock):
    shadow = await make(hass)
    for _ in range(3):
        scene(hass, pcc_w=-(MIN_POWER_KW * 1000 - 50))
        report = look(shadow, house=outlook())
        assert report["pv_charge"]["reason"] == "below_minimum" and steps(report) == []
        _clock.tick(RESTART_HOLD)


async def test_a_running_car_is_paused_when_the_available_power_drops_below_the_minimum(hass):
    scene(hass, paused="off", dynamic="on", intensity="6", deye=MODE_TO_LOAD,
          wallbox_w=4200.0, pcc_w=1500.0)  # 4.2 kW drawn, 1.5 kW of it imported: 2.7 kW
    report = look(await make(hass), house=outlook())
    assert report["pv_charge"]["available_kw"] == 2.7
    assert report["pv_charge"]["reason"] == "below_minimum"
    assert steps(report) == [("pause", True), ("deye_mode", MODE_TO_CT)]
    assert [i["phase"] for i in report["intents"]] == ["protect", "restore"]


async def test_a_running_car_with_enough_available_power_is_left_to_the_modulation(hass):
    scene(hass, paused="off", dynamic="on", intensity="9", deye=MODE_TO_LOAD,
          wallbox_w=6200.0, pcc_w=0.0)
    report = look(await make(hass), house=outlook())
    assert report["pv_charge"]["reason"] == "charging_from_surplus" and steps(report) == []


async def test_a_running_car_without_the_inverter_in_load_is_paused(hass):
    scene(hass, paused="off", dynamic="on", deye=MODE_TO_CT, wallbox_w=6200.0, pcc_w=0.0)
    report = look(await make(hass), house=outlook())
    assert report["pv_charge"]["reason"] == "inverter_mode_wrong"
    assert steps(report) == [("pause", True)]


async def test_a_restart_waits_for_the_surplus_to_hold_again_after_a_dip(hass, _clock):
    shadow = await make(hass)
    scene(hass)
    look(shadow, house=outlook())
    _clock.tick(timedelta(minutes=6))
    scene(hass, pcc_w=-1000.0)  # a dip below the minimum
    assert look(shadow, house=outlook())["pv_charge"]["reason"] == "below_minimum"
    _clock.tick(timedelta(minutes=6))  # 12 minutes since the first look, 6 since the dip
    scene(hass)
    assert look(shadow, house=outlook())["pv_charge"]["reason"] == "waiting_for_surplus"
    _clock.tick(RESTART_HOLD)
    scene(hass)
    assert look(shadow, house=outlook())["pv_charge"]["reason"] == "starting"


# --- protections and unknown data -------------------------------------------------------------


@pytest.mark.parametrize("guard,reason", [
    ({**GUARD, "ev_current_cap_a": 4.0}, "ceiling_below_minimum"),
    ({**GUARD, "stale": True}, "ceiling_unavailable"),
    (None, "ceiling_unavailable"),
])
async def test_a_ceiling_below_the_minimum_or_unknown_pauses(hass, guard, reason):
    scene(hass, paused="off", dynamic="on", deye=MODE_TO_LOAD, wallbox_w=6200.0, pcc_w=0.0)
    report = look(await make(hass), guard=guard, house=outlook())
    assert report["pv_charge"]["reason"] == reason
    assert ("pause", True) in steps(report)


async def test_the_guard_pause_wins_over_surplus_charging(hass):
    scene(hass, paused="off", dynamic="on", deye=MODE_TO_LOAD, wallbox_w=6200.0, pcc_w=0.0)
    report = look(await make(hass), guard={**GUARD, "ev_paused": True}, house=outlook())
    assert report["state"] == "curtailed" and "pv_charge" in report
    assert report["pv_charge"]["reason"] == "not_applicable"
    assert steps(report) == [("pause", True), ("deye_mode", MODE_TO_CT)]


async def test_over_the_trip_level_the_ceiling_only_goes_down(hass):
    scene(hass, paused="off", dynamic="on", intensity="10", maxi="16", deye=MODE_TO_LOAD,
          wallbox_w=6200.0, pcc_w=0.0)
    report = look(await make(hass), guard={**GUARD, "import_a": 25.0}, house=outlook())
    assert ("max_intensity", 10.0) in steps(report)
    assert not [s for s in steps(report) if s[0] == "intensity"]


async def test_a_battery_charging_from_the_grid_pauses_the_car(hass):
    scene(hass, paused="off", dynamic="on", deye=MODE_TO_LOAD, wallbox_w=6200.0, pcc_w=0.0)
    report = look(await make(hass), house=outlook(), grid_charging=True)
    assert report["pv_charge"]["reason"] == "grid_charging_busy"
    assert steps(report) == [("pause", True), ("deye_mode", MODE_TO_CT)]


@pytest.mark.parametrize("what", ["power_gone", "power_stale", "power_unit", "pcc_stale",
                                  "pcc_missing", "no_power_entity"])
async def test_stale_or_unknown_measurements_pause(hass, _clock, what):
    over = {"paused": "off", "dynamic": "on", "deye": MODE_TO_LOAD, "wallbox_w": 6200.0,
            "pcc_w": 0.0}
    scene(hass, **over)
    config = pv_config(ev_wallbox_power_entity=None) if what == "no_power_entity" else None
    shadow = await make(hass, config)
    if what == "power_gone":
        hass.states.async_set(PWR, "unavailable", {"unit_of_measurement": "W"})
    elif what == "power_unit":
        hass.states.async_set(PWR, "6200", {"unit_of_measurement": "A"})
    elif what == "pcc_missing":
        hass.states.async_set(POWERS[1], "unavailable")
    elif what in ("power_stale", "pcc_stale"):
        _clock.tick(timedelta(seconds=150))
        scene(hass, **over, skip=(PWR,) if what == "power_stale" else POWERS)
    report = look(shadow, house=outlook())
    assert report["pv_charge"]["available_kw"] is None
    assert report["pv_charge"]["reason"] == "surplus_unknown"
    assert steps(report) == [("pause", True), ("deye_mode", MODE_TO_CT)]


async def test_a_car_that_is_away_is_paused_and_the_inverter_goes_back_to_ct(hass):
    scene(hass, paused="off", dynamic="on", deye=MODE_TO_LOAD, wallbox_w=6200.0, pcc_w=0.0,
          plugged="off")
    report = look(await make(hass), house=outlook())
    assert report["state"] == "away"
    assert steps(report) == [("pause", True), ("deye_mode", MODE_TO_CT)]
    assert report["pv_charge"] == {"live": True, "phase": None, "available_kw": None,
                                   "reason": "not_applicable"}


async def test_without_the_inverter_mode_under_control_the_car_is_paused(hass):
    scene(hass, paused="off", dynamic="on", wallbox_w=6200.0, pcc_w=0.0)
    report = look(await make(hass, pv_config(ev_deye_mode_entity=None)), house=outlook())
    assert report["pv_charge"]["reason"] == "inverter_mode_unavailable"
    assert steps(report) == [("pause", True)]


# --- phase B ----------------------------------------------------------------------------------


async def enough_level(hass):
    scene(hass)
    return look(await make(hass), house=outlook(**LOW_NEED))["battery_enough_pct"]


def running(hass, *, floors, deye=MODE_TO_LOAD):
    scene(hass, paused="off", dynamic="on", intensity="9", deye=deye, wallbox_w=6200.0,
          pcc_w=0.0, floors=floors)


async def test_phase_b_needs_the_battery_above_enough_and_the_floors_in_place(hass):
    enough = await enough_level(hass)
    assert 20 < enough < 100
    above = outlook(battery_soc_pct=enough + B_ENTER_MARGIN_PCT, **LOW_NEED)
    shadow = await make(hass)
    running(hass, floors=20)  # floors not raised yet
    report = look(shadow, house=above)
    assert report["pv_charge"]["phase"] == PHASE_A and shadow.floor_request_pct == enough
    assert steps(report) == []  # the inverter stays in "to load" until the floors are in place
    running(hass, floors=enough)
    report = look(shadow, house=above)
    assert report["pv_charge"]["phase"] == PHASE_B
    assert steps(report) == [("deye_mode", MODE_TO_CT)]
    running(hass, floors=enough, deye=MODE_TO_CT)
    assert steps(look(shadow, house=above)) == []


@pytest.mark.parametrize("what", ["floors_not_managed", "floors_not_live", "battery_unknown",
                                  "enough_unknown", "paused"])
async def test_phase_b_is_not_used_without_what_it_needs(hass, what):
    enough = await enough_level(hass)
    soc = enough + 10
    config = pv_config(manage_floors=False) if what == "floors_not_managed" else None
    shadow = await make(hass, config)
    running(hass, floors=enough)
    house = outlook(battery_soc_pct=None if what == "battery_unknown" else soc, **LOW_NEED)
    if what == "enough_unknown":
        house = outlook(unavailable="pv_forecast_missing", pv_kw=None)
    if what == "paused":
        scene(hass, floors=enough)  # not running
    report = look(shadow, house=house, floors_live=what != "floors_not_live")
    assert report["pv_charge"]["phase"] == PHASE_A
    assert shadow.floor_request_pct is None
    assert ("deye_mode", MODE_TO_CT) not in steps(report)


async def test_the_phases_have_a_margin_so_they_do_not_flap(hass):
    enough = await enough_level(hass)
    shadow = await make(hass)

    def phase(soc, deye=MODE_TO_LOAD):
        running(hass, floors=enough, deye=deye)
        return look(shadow, house=outlook(battery_soc_pct=soc, **LOW_NEED))["pv_charge"]["phase"]

    assert phase(enough + B_ENTER_MARGIN_PCT - 0.5) == PHASE_A  # not far enough above yet
    assert phase(enough + B_ENTER_MARGIN_PCT) == PHASE_B
    assert phase(enough, MODE_TO_CT) == PHASE_B  # at the level it stays
    assert phase(enough - B_EXIT_MARGIN_PCT, MODE_TO_CT) == PHASE_B
    assert phase(enough - B_EXIT_MARGIN_PCT - 0.5, MODE_TO_CT) == PHASE_A
    assert phase(enough + 1.0, MODE_TO_CT) == PHASE_A  # and does not come back inside the margin


async def test_leaving_phase_b_pauses_the_car_and_holds_the_floors_until_it_stands(hass):
    enough = await enough_level(hass)
    shadow = await make(hass)
    running(hass, floors=enough, deye=MODE_TO_CT)
    look(shadow, house=outlook(battery_soc_pct=enough + 5, **LOW_NEED))
    assert shadow.floor_request_pct == enough
    low = outlook(battery_soc_pct=enough - 10, **LOW_NEED)
    report = look(shadow, house=low)  # still running on the battery: the floors stay up
    assert report["pv_charge"]["reason"] == "inverter_mode_wrong"
    assert steps(report) == [("pause", True)] and shadow.floor_request_pct == enough
    scene(hass, paused="on", deye=MODE_TO_CT, floors=enough)  # the pause went through
    look(shadow, house=low)
    assert shadow.floor_request_pct is None


async def test_the_floor_table_lifts_every_floor_to_the_asked_level():
    params = FloorParams(reserve_pct=20.0, outlook_margin_pct=5.0, dip_floor_pct=10.0)
    def plan(**over):
        ctx = FloorContext(
            now=datetime(2026, 10, 28, 12, 0, tzinfo=UTC), tz=UTC,
            slot_starts=tuple(time(h) for h in (0, 4, 8, 12, 16, 20)),
            is_nt_at=lambda t: t.hour < 6, hold_floor_pct=None, **over)
        return floor_plan(params, ctx)

    base, lifted = plan(), plan(ev_floor_pct=47.0)
    assert plan(ev_floor_pct=None) == base and max(base.floors) < 47.0
    assert lifted.floors == (50.0,) * 6
    assert lifted.sanity_error() is None and "slot1:ev_battery_enough" in lifted.reasons


# --- the writes, through the executor ---------------------------------------------------------


async def run_cycle(hass, executor, shadow, *, house=None, now=None):
    house = house or outlook()
    report = look(shadow, house=house)
    return report, await executor.async_apply(
        report, now=now or dt_util.utcnow(), recheck=lambda: look(shadow, house=house))


def live_executor(hass, config):
    io = DeviceIO(hass, call_timeout_s=0.3, readback_timeout_s=0.3, poll_interval_s=0.02)
    return EvExecutor(io, config, Gates(hass, shadow_entity=config.shadow_entity,
                                        feature_entity=config.feature_entity))


async def test_a_start_is_written_in_order_and_confirmed(storage_hass, _clock):
    FakeInverter(storage_hass)
    hass = storage_hass
    shadow = await make(hass)
    executor = live_executor(hass, shadow.config)
    scene(hass)
    report, out = await run_cycle(hass, executor, shadow)
    assert out.result == "nothing_to_do"  # the surplus has not held yet
    _clock.tick(RESTART_HOLD)
    scene(hass)
    report, out = await run_cycle(hass, executor, shadow)
    assert out.result == "done", out.reason
    assert [(w.op.entity_id, w.op.value) for w in out.writes] == [
        (DEYE, MODE_TO_LOAD), (INTENSITY, 6.0), (DYNAMIC, True), (PAUSE, False)]
    assert report["state"] == "pv_charge"
    assert hass.states.get(PAUSE).state == "off" and hass.states.get(DEYE).state == MODE_TO_LOAD


async def test_restarts_wait_after_a_pause_and_are_limited_per_hour(storage_hass):
    FakeInverter(storage_hass)
    executor = live_executor(storage_hass, pv_config())
    start = {"state": "pv_charge", "intents": [_step("pause", False, "enable")]}
    pause = {"state": "pv_charge", "intents": [_step("pause", True, "protect")]}
    scene(storage_hass, paused="off", dynamic="on")
    await executor.async_apply(pause, now=NOW, recheck=lambda: None)
    scene(storage_hass, deye=MODE_TO_LOAD, dynamic="on")
    soon = NOW + RESTART_HOLD - timedelta(seconds=1)
    out = await executor.async_apply(start, now=soon, recheck=lambda: start)
    assert out.result == "held" and out.reason == "restart hold after a pause"
    t = NOW + RESTART_HOLD
    for _ in range(MAX_UNPAUSES_PER_HOUR):
        scene(storage_hass, deye=MODE_TO_LOAD, dynamic="on")
        out = await executor.async_apply(start, now=t, recheck=lambda: start)
        assert out.result == "done"
        t += timedelta(minutes=1)
    scene(storage_hass, deye=MODE_TO_LOAD, dynamic="on")
    out = await executor.async_apply(start, now=t, recheck=lambda: start)
    assert out.result == "held" and out.reason == "too many restarts in the last hour"


async def test_the_executor_holds_a_start_while_the_battery_charges_from_the_grid(storage_hass):
    FakeInverter(storage_hass)
    config = pv_config()
    io = DeviceIO(storage_hass, call_timeout_s=0.3, readback_timeout_s=0.3, poll_interval_s=0.02)
    executor = EvExecutor(io, config, Gates(storage_hass, shadow_entity=config.shadow_entity,
                                            feature_entity=config.feature_entity),
                          grid_busy=lambda: True)
    scene(storage_hass)
    storage_hass.states.async_set(CONFIG.shadow_entity, "off")
    start = {"state": "pv_charge", "intents": [_step("deye_mode", MODE_TO_LOAD),
                                               _step("pause", False, "enable")]}
    out = await executor.async_apply(start, now=NOW, recheck=lambda: start)
    assert out.result == "held" and storage_hass.states.get(PAUSE).state == "on"


async def test_a_pause_is_always_written_even_with_the_battery_busy(storage_hass):
    FakeInverter(storage_hass)
    config = pv_config()
    io = DeviceIO(storage_hass, call_timeout_s=0.3, readback_timeout_s=0.3, poll_interval_s=0.02)
    executor = EvExecutor(io, config, Gates(storage_hass, shadow_entity=config.shadow_entity,
                                            feature_entity=config.feature_entity),
                          grid_busy=lambda: True)
    scene(storage_hass, paused="off", dynamic="on", deye=MODE_TO_LOAD)
    storage_hass.states.async_set(CONFIG.shadow_entity, "off")
    plan = {"state": "pv_charge", "intents": [_step("pause", True, "protect"),
                                              _step("deye_mode", MODE_TO_CT, "restore")]}
    out = await executor.async_apply(plan, now=NOW, recheck=lambda: None)
    assert out.result == "done" and storage_hass.states.get(DEYE).state == MODE_TO_CT


# --- pure plan --------------------------------------------------------------------------------


def facts(**over):
    base = {"paused": True, "intensity_a": 16.0, "max_intensity_a": 16.0, "dynamic_on": False,
            "deye_mode": MODE_TO_CT, "deye_mode_managed": True}
    return WallboxFacts(**{**base, **over})


def test_an_incomplete_wallbox_state_never_lets_a_start_through():
    out, withheld, why = plan_pv_intents(
        facts(intensity_a=None), cap_a=16.0, phase=PHASE_A, available_kw=8.0, grid_busy=False,
        surplus_held=True)
    assert out == () and withheld == "wallbox state incomplete"


def test_next_phase_without_a_running_car_is_always_a():
    assert next_phase(True, running=False, soc_pct=100.0, enough_pct=40.0, floors_managed=True,
                      floors_in_place=True) == (PHASE_A, False)


# --- the sun credit ---------------------------------------------------------------------------


async def credit_report(hass, *, live, intervals=LATE_NT, soc="80", house=None):
    _car(hass, soc=soc)
    _wallbox(hass, paused="on", intensity="16", dynamic="off")
    start = (NOW + DEADLINE_H * H).isoformat()
    _calendar(hass, [{"start": start, "end": start, "summary": "EV 100"}])
    config = pv_config(ev_pv_charge_live=live)
    shadow = EvShadow(hass, config)
    await shadow.async_refresh_calendar(NOW)
    return shadow.evaluate(
        NOW, None, True, tariff=lambda d: TariffFacts(False, 3.0, True),
        nt_intervals=intervals, house=house or outlook(), drive_tomorrow="unknown")


async def test_the_credit_shortens_the_plan_only_when_live_and_the_off_peak_time_covers_all(hass):
    off = await credit_report(hass, live=False)
    on = await credit_report(hass, live=True)
    assert off["request"]["sun_credit_reason"] == "not_live"
    assert off["request"]["sun_credit_kwh"] == 0.0 and off["request"]["grid_kwh"] == 15.6
    request = on["request"]
    assert request["sun_credit_reason"] == "credited"
    assert request["sun_credit_kwh"] == request["sun_credit_kwh_if_live"] == 15.6
    assert request["grid_kwh"] == 0.0 and request["planned_reason"] == "sun_credit"
    # the whole energy comes from the sun: no grid charge is planned, the car limit is up already
    assert on["grid_charge"]["allowed"] is False
    assert on["car_limit_desired"] == 100.0 and off["car_limit_desired"] is None
    assert on["pv_charge"]["live"] is True and on["not_evaluated"] == ["battery_assist"]


async def test_without_the_off_peak_cover_the_plan_is_the_one_without_credit(hass):
    off = await credit_report(hass, live=False, intervals=EARLY_NT_ONLY)
    on = await credit_report(hass, live=True, intervals=EARLY_NT_ONLY)
    assert on["request"]["sun_credit_reason"] == "nt_after_sun_insufficient"
    assert on["request"]["sun_credit_kwh"] == 0.0
    for key in ("planned_start", "planned_end", "planned_windows", "planned_reason",
                "grid_kwh"):
        assert on["request"][key] == off["request"][key]
    assert on["grid_charge"] == off["grid_charge"]
    assert on["car_limit_desired"] == off["car_limit_desired"]


async def test_a_partial_credit_leaves_the_rest_to_the_off_peak_plan(hass):
    short_sun = outlook(pv_kw=lambda t: 8.0 if 9 <= t.hour < 12 else 0.0)
    off = await credit_report(hass, live=False, soc="70", house=short_sun)
    on = await credit_report(hass, live=True, soc="70", house=short_sun)
    request = on["request"]
    assert request["sun_credit_reason"] == "credited"
    assert request["energy_needed_kwh"] == 23.4
    assert 0 < request["sun_credit_kwh"] < 23.4
    assert request["grid_kwh"] == pytest.approx(23.4 - request["sun_credit_kwh"], abs=0.11)

    def hours(report):
        return sum((datetime.fromisoformat(w["end"]) - datetime.fromisoformat(w["start"]))
                   .total_seconds() / 3600 for w in report["request"]["planned_windows"])

    assert hours(on) == pytest.approx(hours(off) * request["grid_kwh"] / 23.4, rel=0.05)
    assert request["planned_reason"] != "sun_credit" and on["car_limit_desired"] == 100.0


async def test_the_unknown_forecast_gives_no_credit_even_when_live(hass):
    on = await credit_report(hass, live=True, house=outlook(unavailable="pv_forecast_missing",
                                                            pv_kw=None))
    assert on["request"]["sun_credit_kwh"] == 0.0
    assert on["request"]["sun_credit_reason"] == "forecast_unknown"
    assert on["car_limit_desired"] is None


