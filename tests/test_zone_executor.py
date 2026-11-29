"""The zone executor (1.5.0, F0/F1) against the fake myVAILLANT integration, and the cloud budget."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from tests.fake_home_assistant import MV_HOT_WATER, MV_OUTDOOR, MV_POWER, MV_ZONE_1, MV_ZONE_2, TOKEN, FakeHomeAssistant
from tests.support import eventually
from vaillant_eebus.api import INGRESS_CLIENT, create_app
from vaillant_eebus.bridge_client import Backoff, BridgeClient
from vaillant_eebus.cloud_budget import BudgetLevel, CloudBudget
from vaillant_eebus.energy import EnergyMeter
from vaillant_eebus.ha_client import HomeAssistantClient
from vaillant_eebus.hems.config import HemsSettings, PlannerMode, ZoneConfig, ZoneKind
from vaillant_eebus.hems.executor import LIFESIGN_ENTITY, ZoneExecutor
from vaillant_eebus.hems.forecast import hour_start
from vaillant_eebus.hems.rules import Part, Plan, PlanHour, ZoneHour
from vaillant_eebus.hems.service import HemsService
from vaillant_eebus.home_assistant import HomeAssistant
from vaillant_eebus.log_store import LogCategory, LogStore
from vaillant_eebus.myvaillant import MyVaillantLink, MyVaillantState
from vaillant_eebus.pairing import ConnectionState, PairingService
from vaillant_eebus.rooms.service import RoomControl
from vaillant_eebus.settings import Connection, MyVaillantEntities, OperatingMode, SettingsStore
from vaillant_eebus.state import Zone
from vaillant_eebus.write_gate import SetHotWaterMode, SetZoneMode, SetZoneOverride, Source, WriteGate, WriteRejected

ZONE_COMMANDS = ("mypyllant.set_quick_veto", "mypyllant.cancel_quick_veto", "climate.set_hvac_mode")


class Clock:
    def __init__(self) -> None:
        # A quarter past the hour: durations up to the next planned change are not whole hours.
        self.now = datetime.now(UTC).replace(minute=15, second=0, microsecond=0)

    def __call__(self) -> datetime:
        return self.now


class FakeHems:
    """What the executor needs from the energy management: the plan and F1's decision."""

    def __init__(self) -> None:
        self.plan: Plan | None = None
        self.would: str | None = None
        self.frost_active = False

    def on_update(self, listener: Callable[[], None]) -> None:
        pass

    def set_control_status(self, status: Callable[[], Any]) -> None:
        pass

    def floor_zone(self) -> str | None:
        return MV_ZONE_1

    def zone1_would(self) -> str | None:
        return self.would


@dataclass
class Rig:
    fake: FakeHomeAssistant
    settings: SettingsStore
    device: MyVaillantState
    gate: WriteGate
    budget: CloudBudget
    hems: FakeHems
    executor: ZoneExecutor
    log: LogStore
    clock: Clock
    monotonic: list[float]
    home: HomeAssistant
    energy: EnergyMeter

    def plan_night(self, off: Callable[[int], bool], zone_id: str = MV_ZONE_2, shift: float = 0.0) -> None:
        """F3: the zone switched off (or lowered) in the night window, hour by hour."""
        start = hour_start(self.clock.now)
        self.hems.plan = Plan(
            created_at=self.clock.now,
            hours=[
                PlanHour(
                    start=start + timedelta(hours=index),
                    outdoor_c=None,
                    humidity=None,
                    defrost=None,
                    heat_w=None,
                    electricity_w=None,
                    frost=False,
                    zones=[
                        ZoneHour(
                            zone_id=zone_id,
                            shift_k=shift if not off(index) else 0.0,
                            target_c=None,
                            flow_c=None,
                            block=False,
                            night=True,
                            parts={Part.NIGHT: shift} if shift and not off(index) else {},
                            off=off(index),
                        )
                    ],
                    rooms=[],
                    reasons=["Nachtabsenkung"],
                )
                for index in range(12)
            ],
        )

    def plan(self, shift: Callable[[int], float], zone_id: str = MV_ZONE_2) -> None:
        start = hour_start(self.clock.now)
        self.hems.plan = Plan(
            created_at=self.clock.now,
            hours=[
                PlanHour(
                    start=start + timedelta(hours=index),
                    outdoor_c=None,
                    humidity=None,
                    defrost=None,
                    heat_w=None,
                    electricity_w=None,
                    frost=False,
                    zones=[
                        ZoneHour(
                            zone_id=zone_id,
                            shift_k=shift(index),
                            target_c=None,
                            flow_c=None,
                            block=False,
                            night=False,
                            parts={Part.FLOW: shift(index)} if shift(index) else {},
                        )
                    ],
                    rooms=[],
                    reasons=["Vorlauf tiefer: alle Räume versorgt"],
                )
                for index in range(12)
            ],
        )

    def calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [(service, body) for service, body, _ in self.fake.service_calls if service in ZONE_COMMANDS]

    def zone(self, zone_id: str) -> Zone:
        current = self.device.current
        assert current is not None
        return next(zone for zone in current.zones if zone.id == zone_id)

    def later(self, minutes: float) -> None:
        self.clock.now += timedelta(minutes=minutes)
        # The energy management plans again every 15 min: the same plan, made now (the executor takes only a
        # plan of the hour now).
        if self.hems.plan is not None:
            self.hems.plan = replace(self.hems.plan, created_at=self.clock.now)

    async def settle(self) -> None:
        """Let the gate's follow of the sent values end (confirmed plus its settling time)."""
        self.monotonic[0] += 120.0
        # Any new state makes the gate check its deadlines.
        self.fake.change(MV_OUTDOOR, str(4.5 + self.monotonic[0] / 1000))
        await eventually(lambda: not self.gate.pending and not self._settling())

    def _settling(self) -> bool:
        from vaillant_eebus.write_gate import Control

        return any(
            self.gate.settling(control, zone_id)
            for control in (Control.ZONE_SETPOINT, Control.ZONE_MODE)
            for zone_id in (MV_ZONE_1, MV_ZONE_2)
        )

    def settings_hems(self, **changes: Any) -> None:
        self.settings.update(lambda current: replace(current, hems=replace(current.hems, **changes)))


@pytest.fixture
async def rig(
    fake_ha: FakeHomeAssistant,
    settings_store: SettingsStore,
    log_store: LogStore,
    bridge_client: BridgeClient,
    pairing: PairingService,
    tmp_path: Path,
) -> AsyncIterator[Rig]:
    clock = Clock()
    fake_ha.add_myvaillant()
    # Zone 2 in auto, its time program at 21 °C.
    fake_ha.programs[MV_ZONE_2] = 21.0
    fake_ha.change(MV_ZONE_2, "auto", temperature=21.0)
    settings_store.update(
        lambda current: replace(
            current,
            connection=Connection.MYVAILLANT,
            operating_mode=OperatingMode.LIVE,
            myvaillant=MyVaillantEntities(
                zones=(MV_ZONE_1, MV_ZONE_2), hot_water=MV_HOT_WATER, outdoor_temperature=MV_OUTDOOR, power=MV_POWER
            ),
            hems=HemsSettings(
                mode=PlannerMode.CONTROL,
                zones=(ZoneConfig(MV_ZONE_1, kind=ZoneKind.FLOOR), ZoneConfig(MV_ZONE_2, kind=ZoneKind.RADIATOR)),
                # F2 drives the quick veto in these tests.
                flow_mode=PlannerMode.CONTROL,
                zone1_mode=PlannerMode.CONTROL,
            ),
        )
    )
    monotonic = [1000.0]
    async with HomeAssistantClient(
        fake_ha.url, TOKEN, log=log_store, backoff=Backoff(initial=0.05, maximum=0.2), refresh_interval=60
    ) as client:
        device = MyVaillantState(settings_store, available=True)
        energy = EnergyMeter(device, tmp_path)
        home = HomeAssistant(settings_store, device, energy, log_store, client)
        budget = CloudBudget(tmp_path, settings_store, log_store, clock=clock)
        gate = WriteGate(
            bridge_client,
            pairing,
            device,
            settings_store,
            log_store,
            link=MyVaillantLink(client, device, settings_store),
            budget=budget,
            rate_limit_s=0,
            clock=lambda: monotonic[0],
        )
        hems = FakeHems()
        executor = ZoneExecutor(cast(HemsService, hems), gate, device, settings_store, log_store, tmp_path, clock=clock)
        tasks = [asyncio.create_task(client.run()), asyncio.create_task(gate.run())]
        await eventually(lambda: device.connection_state() is ConnectionState.CONNECTED)
        yield Rig(
            fake_ha, settings_store, device, gate, budget, hems, executor, log_store, clock, monotonic, home, energy
        )
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def messages(log: LogStore, category: LogCategory | None = None) -> list[str]:
    return [entry.message for entry in (await log.page(category=category)).entries]


# --- quick veto (F0) ------------------------------------------------------------------------------


async def test_a_shift_becomes_a_quick_veto_until_the_next_planned_change(rig: Rig) -> None:
    # -1 K now and in the next hour, then nothing: the change comes in 1 h 45 min -> 2 h.
    rig.plan(lambda index: -1.0 if index < 2 else 0.0)

    await rig.executor.step()

    assert rig.calls() == [
        ("mypyllant.set_quick_veto", {"entity_id": MV_ZONE_2, "temperature": 20.0, "duration_hours": 2})
    ]
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    state = next(zone for zone in rig.executor.status().zones if zone.zone_id == MV_ZONE_2)
    assert (state.override_c, state.shift_k) == (20.0, -1.0)
    assert rig.budget.status().sent == 1

    # Back to 0: the own quick veto ends at once, without waiting for the interval.
    await rig.settle()
    rig.plan(lambda _index: 0.0)
    rig.later(5)
    await rig.executor.step()

    assert rig.calls()[-1] == ("mypyllant.cancel_quick_veto", {"entity_id": MV_ZONE_2})
    await eventually(lambda: not rig.zone(MV_ZONE_2).override)
    await rig.settle()
    await rig.executor.step()
    # No outside change: the zone gets no rest, nothing more is sent.
    assert len(rig.calls()) == 2
    assert not any("in Ruhe" in message for message in await messages(rig.log, LogCategory.HEMS))


async def test_changes_wait_for_the_interval_and_a_quick_veto_is_renewed_before_its_end(rig: Rig) -> None:
    rig.plan(lambda _index: -1.0)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    await rig.settle()

    # A deeper shift 10 min later waits for the 30 min interval.
    rig.plan(lambda _index: -1.5)
    rig.later(10)
    await rig.executor.step()
    assert len(rig.calls()) == 1
    waiting = next(zone for zone in rig.executor.status().zones if zone.zone_id == MV_ZONE_2).waiting
    assert waiting is not None and waiting.startswith("Abstand")

    rig.later(25)
    await rig.executor.step()
    assert rig.calls()[-1][1]["temperature"] == 19.5
    await eventually(lambda: rig.zone(MV_ZONE_2).setpoint is not None and rig.zone(MV_ZONE_2).setpoint.value == 19.5)  # type: ignore[union-attr]
    await rig.settle()

    # No change in the plan: 4 h, renewed 10 min before the end with the same value.
    rig.later(4 * 60 - 12)
    await rig.executor.step()
    assert len(rig.calls()) == 2
    rig.later(5)
    await rig.executor.step()
    assert rig.calls()[-1] == (
        "mypyllant.set_quick_veto",
        {"entity_id": MV_ZONE_2, "temperature": 19.5, "duration_hours": 4},
    )


async def test_up_goes_out_without_the_interval(rig: Rig) -> None:
    # F2 (1.5.0): a room lacking heat brings the shift back at once, not after the 30 min interval.
    rig.plan(lambda _index: -1.5)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    await rig.settle()

    rig.plan(lambda _index: -0.5)
    rig.later(5)
    await rig.executor.step()

    assert rig.calls()[-1][1]["temperature"] == 20.5


async def test_the_night_switches_a_zone_off_and_back_to_auto(rig: Rig) -> None:
    # F3 on "Steuern": the plan's hour says off -> "Aus"; then no longer -> back to auto.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)

    await rig.executor.step()

    assert rig.calls() == [("climate.set_hvac_mode", {"entity_id": MV_ZONE_2, "hvac_mode": "off"})]
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    state = next(zone for zone in rig.executor.status().zones if zone.zone_id == MV_ZONE_2)
    assert state.off and state.night_off
    assert MV_ZONE_2 in rig.executor.sensors()[0].attributes["ausgeschaltet"]

    rig.plan_night(lambda _index: False)
    rig.later(5)
    await rig.executor.step()

    assert rig.calls()[-1] == ("climate.set_hvac_mode", {"entity_id": MV_ZONE_2, "hvac_mode": "auto"})


async def test_f1_leaves_a_zone_off_for_the_night_alone(rig: Rig) -> None:
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.fake.change(MV_ZONE_1, "auto", temperature=21.0)
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "auto")
    rig.plan_night(lambda _index: True, zone_id=MV_ZONE_1)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()

    # The heat pump runs: F1 would set zone 1 to auto - not while F3 has it off for the night.
    rig.hems.would = "auto"
    rig.later(10)
    await rig.executor.step()

    assert [body.get("hvac_mode") for _service, body in rig.calls()] == ["off"]


async def test_the_minimum_power_is_a_quick_veto_of_the_night(rig: Rig) -> None:
    rig.settings_hems(night_mode=PlannerMode.CONTROL, flow_mode=PlannerMode.PREVIEW)
    rig.plan_night(lambda _index: False, shift=-1.5)

    await rig.executor.step()

    assert rig.calls()[0][0] == "mypyllant.set_quick_veto"
    assert rig.calls()[0][1]["temperature"] == 19.5


async def test_an_outside_quick_veto_gets_the_zone_a_rest(rig: Rig) -> None:
    rig.plan(lambda index: 0.0 if index < 2 else -1.0)
    await rig.executor.step()

    # Someone sets a quick veto in myVAILLANT.
    rig.fake.change(MV_ZONE_2, preset_mode="boost", temperature=23.0, quick_veto_end_date_time=None)
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    rig.plan(lambda _index: -1.0)
    await rig.executor.step()

    assert rig.calls() == []
    state = next(zone for zone in rig.executor.status().zones if zone.zone_id == MV_ZONE_2)
    assert state.rest_reason is not None and "von außen" in state.rest_reason
    assert state.rest_until is not None and state.rest_until - rig.clock.now <= timedelta(hours=3)
    assert any("in Ruhe" in message for message in await messages(rig.log, LogCategory.HEMS))


async def test_a_change_in_the_app_is_a_hand_change(rig: Rig) -> None:
    rig.plan(lambda _index: -1.0)

    await rig.gate.submit(SetZoneOverride(zone_id=MV_ZONE_2, celsius=22.0, hours=3), source=Source.UI)
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    await rig.executor.step()

    assert len(rig.calls()) == 1
    state = next(zone for zone in rig.executor.status().zones if zone.zone_id == MV_ZONE_2)
    assert state.rest_reason == "in der App von Hand geändert"
    # Counted too: every command to the cloud.
    assert rig.budget.status().sent == 1


async def test_preview_and_demo_send_nothing(rig: Rig) -> None:
    rig.settings_hems(flow_mode=PlannerMode.PREVIEW, zone1_mode=PlannerMode.PREVIEW)
    rig.plan(lambda _index: -1.0)
    rig.hems.would = "off"

    await rig.executor.step()

    assert rig.calls() == []
    assert any("Planer würde senden" in message for message in await messages(rig.log, LogCategory.HEMS))
    assert rig.budget.status().would == 1

    rig.settings_hems(flow_mode=PlannerMode.CONTROL)
    rig.settings.update(lambda current: replace(current, operating_mode=OperatingMode.DEMO))
    rig.later(60)
    await rig.executor.step()
    assert rig.calls() == []
    assert any("Demo" in problem for problem in rig.executor.status().problems)


# --- floor heating off/auto (F1) ---------------------------------------------------------------------


async def test_zone1_goes_off_while_the_heat_pump_stands_and_back_to_auto_at_once(rig: Rig) -> None:
    rig.hems.would = "off"
    # Within 5 min of the zone going to auto (the start) it stays on.
    await rig.executor.step()
    assert rig.calls() == []

    rig.later(6)
    await rig.executor.step()
    assert rig.calls() == [("climate.set_hvac_mode", {"entity_id": MV_ZONE_1, "hvac_mode": "off"})]
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()
    assert [zone.off for zone in rig.executor.status().zones if zone.zone_id == MV_ZONE_1] == [True]
    assert rig.executor.sensors()[0].attributes["ausgeschaltet"] == [MV_ZONE_1]

    rig.hems.would = "auto"
    rig.later(1)
    await rig.executor.step()
    assert rig.calls()[-1] == ("climate.set_hvac_mode", {"entity_id": MV_ZONE_1, "hvac_mode": "auto"})
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "auto")
    await rig.settle()

    # Off again only 5 min after that auto.
    rig.hems.would = "off"
    rig.later(2)
    await rig.executor.step()
    assert len(rig.calls()) == 2
    # Never off in frost protection.
    rig.hems.frost_active = True
    rig.later(10)
    await rig.executor.step()
    assert len(rig.calls()) == 2
    assert not any("in Ruhe" in message for message in await messages(rig.log, LogCategory.HEMS))


async def test_the_users_automation_still_switching_stops_f1(rig: Rig) -> None:
    rig.hems.would = "auto"
    await rig.executor.step()

    # The heat pump stands (power below 30 W) and the automation switches zone 1 off, twice.
    rig.fake.set(MV_POWER, "5", unit="W", name="Power")
    for mode in ("off", "auto", "off"):
        rig.fake.change(MV_ZONE_1, mode)
        await eventually(lambda mode=mode: rig.zone(MV_ZONE_1).mode == mode)  # type: ignore[misc]
        if mode == "auto":
            rig.fake.set(MV_POWER, "600", unit="W", name="Power")
            await eventually(
                lambda: (
                    rig.device.current is not None and rig.device.current.measurements["power_consumption"].value == 600
                )
            )
        await rig.executor.step()
        if mode == "auto":
            rig.fake.set(MV_POWER, "5", unit="W", name="Power")
            await eventually(
                lambda: (
                    rig.device.current is not None and rig.device.current.measurements["power_consumption"].value == 5
                )
            )

    status = rig.executor.status()
    assert status.zone1_halted
    assert status.automation_switches_today >= 2
    assert any("Läuft die Automation noch?" in message for message in await messages(rig.log, LogCategory.HEMS))
    rig.executor.resume_zone1()
    assert not rig.executor.status().zone1_halted


# --- fallback --------------------------------------------------------------------------------------


async def test_leaving_control_gives_back_only_what_the_executor_set(rig: Rig) -> None:
    rig.plan(lambda _index: -1.0)
    rig.hems.would = "off"
    await rig.executor.step()
    rig.later(6)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).override and rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()

    rig.settings_hems(mode=PlannerMode.PREVIEW)
    rig.later(1)
    await rig.executor.step()

    assert rig.calls()[-2:] == [
        ("mypyllant.cancel_quick_veto", {"entity_id": MV_ZONE_2}),
        ("climate.set_hvac_mode", {"entity_id": MV_ZONE_1, "hvac_mode": "auto"}),
    ] or rig.calls()[-2:] == [
        ("climate.set_hvac_mode", {"entity_id": MV_ZONE_1, "hvac_mode": "auto"}),
        ("mypyllant.cancel_quick_veto", {"entity_id": MV_ZONE_2}),
    ]


async def test_stopping_releases_and_the_automation_template_names_the_floor_zone(rig: Rig) -> None:
    rig.hems.would = "off"
    await rig.executor.step()
    rig.later(6)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()

    await rig.executor.release("Die App stoppt")

    assert rig.calls()[-1] == ("climate.set_hvac_mode", {"entity_id": MV_ZONE_1, "hvac_mode": "auto"})
    automation = rig.executor.automation()
    assert LIFESIGN_ENTITY in automation
    # Without a life sign: the floor zone and every zone the night may switch off (review 1.5.0, N-3).
    assert "\n".join(["          entity_id:", f"            - {MV_ZONE_1}", f"            - {MV_ZONE_2}"]) in automation
    assert "climate.set_hvac_mode" in automation


async def test_at_the_daily_limit_only_the_way_back_goes_out(rig: Rig) -> None:
    rig.settings_hems(cloud_commands_max=10)
    for _ in range(10):
        rig.budget.count()
    rig.plan(lambda _index: -1.0)
    rig.hems.would = "off"
    rig.later(6)

    await rig.executor.step()

    assert rig.calls() == []
    assert rig.budget.level is BudgetLevel.FULL
    # The gate itself: the planner's way back goes out, a new quick veto or another command not.
    with pytest.raises(WriteRejected) as full:
        await rig.gate.submit(
            SetZoneOverride(zone_id=MV_ZONE_2, celsius=20.0, hours=2, base_c=21.0), source=Source.PLANNER
        )
    assert full.value.status == 429
    with pytest.raises(WriteRejected) as foreign:
        await rig.gate.submit(SetHotWaterMode(mode="off"), source=Source.PLANNER)
    assert foreign.value.status == 403
    sent = await rig.gate.submit(SetZoneMode(zone_id=MV_ZONE_1, mode="auto"), source=Source.PLANNER)
    assert sent.message.startswith("Nicht gesendet, bereits eingestellt") or sent.sent


# --- review 1.5.0: plan, cloud echo, demo, hand change, band ------------------------------------------------


def restarted(rig: Rig, tmp_path: Path) -> tuple[ZoneExecutor, FakeHems]:
    """The app starts again: the executor's state from zone_control.json, no plan yet."""
    hems = FakeHems()
    executor = ZoneExecutor(
        cast(HemsService, hems), rig.gate, rig.device, rig.settings, rig.log, tmp_path, clock=rig.clock
    )
    return executor, hems


async def test_after_a_restart_nothing_is_sent_until_the_plan_of_the_hour_is_there(rig: Rig, tmp_path: Path) -> None:
    # H-2: the first state came before the first plan; "no plan" was taken for "no shift, not off".
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    rig.plan(lambda _index: -1.0, zone_id=MV_ZONE_1)
    rig.fake.change(MV_ZONE_1, "auto", temperature=21.5)
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "auto")
    rig.later(1)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_1).override)
    await rig.settle()
    before = len(rig.calls())

    again, hems = restarted(rig, tmp_path)
    await again.step()

    assert len(rig.calls()) == before
    waiting = {zone.zone_id: zone.waiting for zone in again.status().zones}
    assert waiting[MV_ZONE_1] == "wartet auf den Plan dieser Stunde"
    # The plan comes and says the same: still nothing to send.
    hems.plan = rig.hems.plan
    await again.step()
    assert len(rig.calls()) == before


async def test_a_plan_from_the_hour_before_is_not_carried_out(rig: Rig) -> None:
    # H-1: a plan made before 5:00 holds the hour 5:00 as planned (off), not as the live night decides it.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda index: index == 1)
    rig.clock.now = hour_start(rig.clock.now) + timedelta(hours=1, seconds=1)

    await rig.executor.step()

    assert rig.calls() == []


async def test_without_a_plan_for_half_an_hour_the_zones_are_given_back(rig: Rig) -> None:
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()

    # Planning stops (no forecast, a fault): the plan is carried out while fresh, then held, then the zone goes
    # back to auto.
    rig.clock.now += timedelta(minutes=20)
    await rig.executor.step()
    rig.clock.now += timedelta(minutes=20)
    await rig.executor.step()
    assert len(rig.calls()) == 1
    rig.clock.now += timedelta(minutes=15)
    await rig.executor.step()

    assert rig.calls()[-1] == ("climate.set_hvac_mode", {"entity_id": MV_ZONE_2, "hvac_mode": "auto"})
    assert any("kein aktueller Plan" in problem for problem in rig.executor.status().problems)


async def test_a_quick_reversal_during_the_cloud_echo_keeps_the_zone_and_sets_it_back(rig: Rig) -> None:
    # H-1: the plan took the off back while the integration still showed the old mode; the executor gave the zone
    # up without a command and it stayed off for good.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.fake.cloud_lag = 1.0
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "auto")

    rig.plan_night(lambda _index: False)
    await rig.executor.step()
    assert len(rig.calls()) == 1
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    rig.later(1)
    await rig.executor.step()

    assert rig.calls()[-1] == ("climate.set_hvac_mode", {"entity_id": MV_ZONE_2, "hvac_mode": "auto"})
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "auto")


async def test_a_zone_left_off_by_a_failed_release_is_named(rig: Rig) -> None:
    # H-3: the API keeps the app live then (demo would never set it back and the life sign goes on).
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()

    # Refused (HTTP 400: certainly not done) and unknown (HTTP 500: maybe done): both leave the zone named.
    for status in (400, 500):
        rig.fake.service_status["climate.set_hvac_mode"] = status
        left = await rig.executor.release("Demo-Betrieb")
        assert left == [rig.zone(MV_ZONE_2).label]
        await rig.settle()
    rig.fake.service_status.clear()
    rig.later(6)

    assert await rig.executor.release("Demo-Betrieb") == []
    assert rig.calls()[-1] == ("climate.set_hvac_mode", {"entity_id": MV_ZONE_2, "hvac_mode": "auto"})


async def test_a_hand_change_in_the_night_window_ends_the_night_for_the_zone(rig: Rig) -> None:
    # M-6: the rest ended after 3 h and the executor switched the zone off again, against the hand change.
    start = (rig.clock.now - timedelta(minutes=15)).time()
    end = (rig.clock.now + timedelta(hours=4, minutes=45)).time()
    rig.settings_hems(night_mode=PlannerMode.CONTROL, night_start=start, night_end=end)
    rig.plan_night(lambda index: index < 5)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    rig.later(1)
    await rig.executor.step()

    rig.fake.change(MV_ZONE_2, "auto", temperature=21.0)
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "auto")
    rig.later(1)
    await rig.executor.step()
    state = next(zone for zone in rig.executor.status().zones if zone.zone_id == MV_ZONE_2)
    assert state.rest_until is not None and state.rest_until >= rig.clock.now + timedelta(hours=4)

    rig.later(3 * 60 + 10)
    await rig.executor.step()
    assert [body.get("hvac_mode") for _service, body in rig.calls()] == ["off"]


async def test_the_night_takes_over_a_floor_zone_f1_switched_off(rig: Rig) -> None:
    # N-1: off by F1 when the night wanted it off; the night's way back then did not reach it.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.hems.would = "auto"
    await rig.executor.step()
    rig.hems.would = "off"
    rig.later(6)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()

    rig.plan_night(lambda _index: True, zone_id=MV_ZONE_1)
    rig.later(1)
    await rig.executor.step()
    assert next(zone for zone in rig.executor.status().zones if zone.zone_id == MV_ZONE_1).night_off

    # A room of zone 1 reached its loss: back to auto, although F1 would keep it off.
    rig.plan_night(lambda _index: False, zone_id=MV_ZONE_1)
    rig.later(1)
    await rig.executor.step()
    assert rig.calls()[-1] == ("climate.set_hvac_mode", {"entity_id": MV_ZONE_1, "hvac_mode": "auto"})


async def test_switching_off_for_the_night_sends_no_quick_veto_command_in_the_same_pass(rig: Rig) -> None:
    # N-9: after the off, the quick veto part still saw the zone in auto and ended its quick veto as well.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan(lambda _index: -1.0)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    await rig.settle()

    rig.plan_night(lambda _index: True)
    rig.later(1)
    await rig.executor.step()

    assert [service for service, _body in rig.calls()] == ["mypyllant.set_quick_veto", "climate.set_hvac_mode"]


async def test_the_gate_holds_the_planner_in_the_band_and_to_four_hours(rig: Rig) -> None:
    # M-8: the band was enforced only in the planner.
    def planner(celsius: float, hours: float, base: float | None) -> SetZoneOverride:
        return SetZoneOverride(zone_id=MV_ZONE_2, celsius=celsius, hours=hours, base_c=base)

    for command, status in (
        (planner(23.5, 2, 21.0), 422),
        (planner(18.5, 2, 21.0), 422),
        (planner(20.0, 6, 21.0), 422),
        (planner(20.0, 2, None), 409),
        (planner(19.0, 2, 20.0), 409),
    ):
        with pytest.raises(WriteRejected) as refused:
            await rig.gate.submit(command, source=Source.PLANNER)
        assert refused.value.status == status
    assert rig.calls() == []
    # The user's own quick veto is not the planner's: any value within the device's limits, up to 12 h.
    await rig.gate.submit(SetZoneOverride(zone_id=MV_ZONE_2, celsius=24.0, hours=12), source=Source.UI)
    assert len(rig.calls()) == 1


async def test_demo_is_refused_while_a_zone_the_planner_switched_off_stays_off(
    rig: Rig, pairing: PairingService
) -> None:
    # H-3: in demo nothing is sent any more and the life sign goes on - the zone would stay off.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    api = create_app(
        pairing,
        rig.device,
        rig.gate,
        rig.log,
        rig.energy,
        rig.home,
        static_dir=None,
        trusted_clients=frozenset({INGRESS_CLIENT}),
        executor=rig.executor,
    )
    transport = httpx.ASGITransport(app=api, client=(INGRESS_CLIENT, 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://x") as http:
        rig.fake.service_status["climate.set_hvac_mode"] = 400
        refused = await http.post("/api/mode", json={"mode": "demo"})
        rig.fake.service_status.clear()
        rig.later(6)
        demo = await http.post("/api/mode", json={"mode": "demo"})

    assert refused.status_code == 409
    assert "bleibt Live" in refused.json()["detail"]
    assert demo.status_code == 200
    assert rig.gate.mode is OperatingMode.DEMO
    assert rig.calls()[-1] == ("climate.set_hvac_mode", {"entity_id": MV_ZONE_2, "hvac_mode": "auto"})


# --- re-review 1.5.0: the cloud echo, the way to demo mode -----------------------------------------------------


def modes(rig: Rig, zone_id: str) -> list[str]:
    return [
        str(body.get("hvac_mode"))
        for service, body in rig.calls()
        if service == "climate.set_hvac_mode" and body.get("entity_id") == zone_id
    ]


def zone_state(rig: Rig, zone_id: str) -> Any:
    return next(zone for zone in rig.executor.status().zones if zone.zone_id == zone_id)


def api_for(rig: Rig, pairing: PairingService, rooms: Any = None) -> httpx.AsyncClient:
    api = create_app(
        pairing,
        rig.device,
        rig.gate,
        rig.log,
        rig.energy,
        rig.home,
        static_dir=None,
        trusted_clients=frozenset({INGRESS_CLIENT}),
        executor=rig.executor,
        rooms=cast(RoomControl, rooms),
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api, client=(INGRESS_CLIENT, 1)), base_url="http://x")


async def f1_off_in_the_echo(rig: Rig) -> None:
    """F1 switches zone 1 off; then the integration shows the cloud's old "auto" for a while (field 1.2.0, #7)."""
    rig.fake.cloud_lag = 1.5
    rig.hems.would = "off"
    await rig.executor.step()
    rig.later(6)
    await rig.executor.step()
    assert modes(rig, MV_ZONE_1) == ["off"]
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "auto")


async def test_a_release_in_the_cloud_echo_keeps_the_own_off_zone_and_names_it(rig: Rig) -> None:
    # H-4: the gate answered "already set" (it saw the old auto), that counted as done - demo followed, and the off
    # arrived afterwards and stayed.
    await f1_off_in_the_echo(rig)

    left = await rig.executor.release("Demo-Betrieb")

    assert left == [rig.zone(MV_ZONE_1).label]
    assert modes(rig, MV_ZONE_1) == ["off"]
    assert zone_state(rig, MV_ZONE_1).off
    # Once the off arrived and settled, the way back goes out.
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()
    rig.later(1)
    assert await rig.executor.release("Demo-Betrieb") == []
    assert modes(rig, MV_ZONE_1) == ["off", "auto"]


async def test_f1_leaving_control_in_the_cloud_echo_sets_zone1_back_once_the_off_arrived(rig: Rig) -> None:
    # H-4: F1's way back gave the zone up on "already set"; the off arriving then looked like the user's automation.
    await f1_off_in_the_echo(rig)

    rig.settings_hems(zone1_mode=PlannerMode.PREVIEW)
    await rig.executor.step()
    assert modes(rig, MV_ZONE_1) == ["off"]
    assert zone_state(rig, MV_ZONE_1).off

    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()
    rig.later(1)
    await rig.executor.step()
    assert modes(rig, MV_ZONE_1) == ["off", "auto"]


async def test_a_pending_auto_with_an_unknown_outcome_is_not_taken_for_given_back(rig: Rig) -> None:
    # H-4: an auto on its way (unknown outcome) made the gate answer "already set" for the second one.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    rig.fake.service_status["climate.set_hvac_mode"] = 500
    rig.plan_night(lambda _index: False)
    rig.later(1)
    await rig.executor.step()
    assert modes(rig, MV_ZONE_2) == ["off", "auto"]

    left = await rig.executor.release("Demo-Betrieb")

    assert left == [rig.zone(MV_ZONE_2).label]
    assert zone_state(rig, MV_ZONE_2).off


async def test_a_restart_in_the_cloud_echo_keeps_the_night_zone_and_sets_it_back(rig: Rig, tmp_path: Path) -> None:
    # H-4: the first state after the start showed the old auto; the zone was given up and the arriving off looked
    # like a hand change - after the window nobody set it back.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.fake.cloud_lag = 1.5
    rig.plan_night(lambda index: index == 0)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "auto")

    # A new gate knows nothing of the command; the plan is not there yet.
    rig.gate._pending.clear()
    again, hems = restarted(rig, tmp_path)
    await again.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    rig.later(1)
    await again.step()
    assert next(zone for zone in again.status().zones if zone.zone_id == MV_ZONE_2).night_off

    rig.clock.now += timedelta(hours=1)
    assert rig.hems.plan is not None
    hems.plan = replace(rig.hems.plan, created_at=rig.clock.now)
    await again.step()
    assert modes(rig, MV_ZONE_2) == ["off", "auto"]


class SlowRooms:
    """The room control hands its thermostats back (calls to Home Assistant); meanwhile the executor runs on."""

    def __init__(self, meanwhile: Callable[[], Any]) -> None:
        self.meanwhile = meanwhile

    async def before_demo(self) -> None:
        await self.meanwhile()


async def test_the_executor_sends_nothing_between_handing_back_and_demo_mode(rig: Rig, pairing: PairingService) -> None:
    # M-12: the pass woken by the hand-back's state set the night's quick veto again while the room control still
    # handed its thermostats back; it then ran on in demo mode.
    rig.settings_hems(night_mode=PlannerMode.CONTROL, flow_mode=PlannerMode.PREVIEW)
    rig.plan_night(lambda _index: False, shift=-1.0)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    await rig.settle()

    async def executor_pass() -> None:
        await eventually(lambda: not rig.zone(MV_ZONE_2).override)
        await rig.executor.step()

    async with api_for(rig, pairing, SlowRooms(executor_pass)) as http:
        demo = await http.post("/api/mode", json={"mode": "demo"})

    assert demo.status_code == 200
    assert rig.gate.mode is OperatingMode.DEMO
    assert [service for service, _body in rig.calls()] == ["mypyllant.set_quick_veto", "mypyllant.cancel_quick_veto"]
    rig.later(30)
    await rig.executor.step()
    assert len(rig.calls()) == 2 and not rig.zone(MV_ZONE_2).override


async def test_a_refused_demo_mode_ends_the_hold(rig: Rig, pairing: PairingService) -> None:
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    rig.fake.service_status["climate.set_hvac_mode"] = 400

    async with api_for(rig, pairing) as http:
        refused = await http.post("/api/mode", json={"mode": "demo"})

    assert refused.status_code == 409
    rig.fake.service_status.clear()
    rig.plan_night(lambda _index: False)
    rig.later(6)
    await rig.executor.step()
    # Still live, the executor acts again: the night is over, the zone goes back to auto.
    assert modes(rig, MV_ZONE_2)[-1] == "auto"


async def test_demo_can_be_forced_and_the_life_sign_rests_while_the_zone_stays_off(
    rig: Rig, pairing: PairingService
) -> None:
    # M-13: as long as myVAILLANT refused the auto, demo mode and a new connection were refused for good.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    rig.fake.service_status["climate.set_hvac_mode"] = 400
    rig.later(6)

    async with api_for(rig, pairing) as http:
        refused = await http.post("/api/mode", json={"mode": "demo"})
        await rig.settle()
        rig.later(6)
        forced = await http.post("/api/mode", json={"mode": "demo", "force": True})

    assert refused.status_code == 409 and refused.json()["force"] is True
    assert forced.status_code == 200 and rig.gate.mode is OperatingMode.DEMO
    assert any("Trotzdem umgestellt" in message for message in await messages(rig.log, LogCategory.HEMS))
    # The life sign rests while the zone stays off, so that the Home Assistant automation sets it back.
    alive = rig.executor.status().lifesign_at
    rig.later(5)
    await rig.executor.step()
    status = rig.executor.status()
    assert status.lifesign_at == alive
    assert any("Lebenszeichen ruht" in problem for problem in status.problems)
    assert rig.executor.sensors()[0].attributes["ausgeschaltet"] == [MV_ZONE_2]

    # The automation (or the user) sets it to auto: no longer the executor's, the life sign goes on.
    rig.fake.service_status.clear()
    rig.fake.change(MV_ZONE_2, "auto", temperature=21.0)
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "auto")
    rig.later(1)
    await rig.executor.step()
    assert rig.executor.status().lifesign_at == rig.clock.now
    assert not zone_state(rig, MV_ZONE_2).off


async def test_a_new_connection_can_be_forced_while_a_zone_stays_off(rig: Rig, pairing: PairingService) -> None:
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    rig.fake.service_status["climate.set_hvac_mode"] = 400
    entities = {"zones": [MV_ZONE_1, MV_ZONE_2], "hot_water": MV_HOT_WATER, "outdoor_temperature": MV_OUTDOOR}
    entities["power"] = MV_POWER

    async with api_for(rig, pairing) as http:
        refused = await http.put("/api/connection", json={"connection": "eebus", "myvaillant": entities})
        await rig.settle()
        rig.later(6)
        forced = await http.put("/api/connection", json={"connection": "eebus", "myvaillant": entities, "force": True})

    assert refused.status_code == 409 and refused.json()["force"] is True
    assert forced.status_code == 200
    assert rig.gate.mode is OperatingMode.DEMO
    assert rig.settings.current.connection is Connection.EEBUS


async def test_after_the_night_gave_zone1_back_f1_leaves_it_on_until_the_window_ends(rig: Rig) -> None:
    # N-12: the night brought zone 1 back for a room at its loss; with the heat pump still standing F1 switched it
    # off again 5 min later, until a room fell below its comfort band.
    start = (rig.clock.now - timedelta(minutes=15)).time()
    end_at = rig.clock.now + timedelta(hours=1, minutes=45)
    rig.settings_hems(night_mode=PlannerMode.CONTROL, night_start=start, night_end=end_at.time())
    rig.hems.would = "auto"
    await rig.executor.step()
    rig.hems.would = "off"
    rig.later(6)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()
    rig.plan_night(lambda _index: True, zone_id=MV_ZONE_1)
    rig.later(1)
    await rig.executor.step()
    assert zone_state(rig, MV_ZONE_1).night_off

    rig.plan_night(lambda _index: False, zone_id=MV_ZONE_1)
    rig.later(1)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "auto")
    await rig.settle()
    for _ in range(3):
        rig.later(10)
        await rig.executor.step()

    assert modes(rig, MV_ZONE_1) == ["off", "auto"]
    assert "F1 schaltet sie bis" in (zone_state(rig, MV_ZONE_1).waiting or "")
    # After the window F1 decides again.
    rig.clock.now = end_at + timedelta(minutes=1)
    rig.later(0)
    await rig.executor.step()
    assert modes(rig, MV_ZONE_1) == ["off", "auto", "off"]


async def test_an_auto_without_an_answer_is_repeated_with_a_growing_pause(rig: Rig) -> None:
    # N-13: with HTTP 500 again and again each attempt went out a few minutes after the last, all counted.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    rig.fake.service_status["climate.set_hvac_mode"] = 500
    rig.plan_night(lambda _index: False)

    sent_at = []
    for _ in range(40):
        rig.later(2)
        before = len(modes(rig, MV_ZONE_2))
        await rig.executor.step()
        if len(modes(rig, MV_ZONE_2)) > before:
            sent_at.append(rig.clock.now)
        await rig.settle()

    # In 80 min: 3 min while a command may still be on its way, then 5, 10, 20, 30 min.
    gaps = [(later - earlier).total_seconds() / 60 for earlier, later in itertools.pairwise(sent_at)]
    assert gaps == [4.0, 6.0, 10.0, 20.0, 30.0]
    assert "neuer Versuch ab" in (zone_state(rig, MV_ZONE_2).waiting or "")


async def test_giving_back_right_after_an_own_command_waits_for_the_gates_few_seconds(rig: Rig) -> None:
    # N-15: release() within the gate's seconds between two commands was refused (429) and named the zone.
    rig.gate._clock = time.monotonic
    rig.gate._rate_limit_s = 0.3
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")

    assert await rig.executor.release("Die App stoppt") == []
    assert modes(rig, MV_ZONE_2) == ["off", "auto"]


async def test_the_first_pass_of_an_hour_waits_for_its_plan_after_a_long_silence(rig: Rig) -> None:
    # N-16: "no plan" counted from the last pass; after more than 30 min without one (heat pump out of reach) the
    # first pass of an hour gave the zones back, seconds before the plan of the hour came.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    plan = rig.hems.plan
    assert plan is not None
    start = hour_start(rig.clock.now)
    rig.clock.now = start + timedelta(hours=1, seconds=1)
    rig.hems.plan = replace(plan, created_at=start + timedelta(minutes=45, seconds=1))

    await rig.executor.step()

    assert modes(rig, MV_ZONE_2) == ["off"] and zone_state(rig, MV_ZONE_2).off
    # Planning stalls: 40 min after the newest plan the zones go back.
    rig.clock.now = start + timedelta(hours=1, minutes=26)
    await rig.executor.step()
    assert modes(rig, MV_ZONE_2) == ["off", "auto"]


# --- short review 1.5.0 (29.11.): F1's auto without an answer, the echo of an own quick veto ---------------------


async def f1_auto_without_an_answer(rig: Rig) -> None:
    """F1 switched zone 1 off; its auto, once the heat pump runs again, gets no answer (HTTP 500)."""
    rig.hems.would = "off"
    await rig.executor.step()
    rig.later(6)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "off")
    await rig.settle()
    rig.fake.service_status["climate.set_hvac_mode"] = 500
    rig.hems.would = "auto"
    rig.later(1)
    await rig.executor.step()
    assert modes(rig, MV_ZONE_1) == ["off", "auto"]


async def test_f1s_auto_without_an_answer_keeps_zone1_the_executors(rig: Rig) -> None:
    # F1 took the zone for given back as soon as its auto went out, also with an unknown outcome: demo mode (or F1
    # leaving "Steuern") then left the floor heating off without an owner.
    await f1_auto_without_an_answer(rig)

    assert zone_state(rig, MV_ZONE_1).off
    assert await rig.executor.release("Demo-Betrieb") == [rig.zone(MV_ZONE_1).label]
    assert rig.executor.sensors()[0].attributes["ausgeschaltet"] == [MV_ZONE_1]


async def test_f1_leaving_control_while_its_auto_has_no_answer_sets_zone1_back(rig: Rig) -> None:
    await f1_auto_without_an_answer(rig)
    rig.settings_hems(zone1_mode=PlannerMode.PREVIEW)
    await rig.settle()
    rig.fake.service_status.clear()
    rig.later(4)

    await rig.executor.step()

    assert modes(rig, MV_ZONE_1) == ["off", "auto", "auto"]
    await eventually(lambda: rig.zone(MV_ZONE_1).mode == "auto")
    await rig.settle()
    rig.later(1)
    await rig.executor.step()
    assert not zone_state(rig, MV_ZONE_1).off


async def own_quick_veto_in_the_echo(rig: Rig) -> None:
    """The executor sets a quick veto; the integration then shows the cloud's state from before for a while."""
    rig.fake.cloud_lag = 2.0
    rig.plan(lambda _index: -1.0)
    await rig.executor.step()
    assert [service for service, _body in rig.calls()] == ["mypyllant.set_quick_veto"]
    # The echo and the fall back to the old state have arrived; the quick veto comes after the lag.
    await asyncio.sleep(0.3)
    assert not rig.zone(MV_ZONE_2).override


async def test_a_restart_in_the_echo_of_an_own_quick_veto_keeps_it_the_executors(rig: Rig, tmp_path: Path) -> None:
    # The first state after the start showed no quick veto: the own one was dropped, and when it arrived it was
    # taken for someone else's - the zone rested for up to 3 h and the night's steps stopped.
    await own_quick_veto_in_the_echo(rig)
    rig.gate._pending.clear()
    again, hems = restarted(rig, tmp_path)
    await again.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    rig.later(1)
    assert rig.hems.plan is not None
    hems.plan = replace(rig.hems.plan, created_at=rig.clock.now)

    await again.step()

    zone = next(item for item in again.status().zones if item.zone_id == MV_ZONE_2)
    assert zone.override_c == 20.0 and zone.rest_until is None
    assert not any("von außen" in message for message in await messages(rig.log, LogCategory.HEMS))
    # The plan back at 0: the executor ends its quick veto.
    rig.plan(lambda _index: 0.0)
    hems.plan = rig.hems.plan
    await again.step()
    assert rig.calls()[-1][0] == "mypyllant.cancel_quick_veto"


async def test_a_plan_back_at_zero_in_the_echo_of_an_own_quick_veto_ends_it(rig: Rig) -> None:
    # The zone did not show the own quick veto yet: the executor forgot it without ending it, and it ran on unseen
    # (up to 4 h) once it arrived.
    await own_quick_veto_in_the_echo(rig)
    rig.plan(lambda _index: 0.0)

    await rig.executor.step()

    assert [service for service, _body in rig.calls()] == ["mypyllant.set_quick_veto", "mypyllant.cancel_quick_veto"]
    await eventually(lambda: rig.zone(MV_ZONE_2).override)
    await eventually(lambda: not rig.zone(MV_ZONE_2).override)
    await rig.settle()
    rig.later(1)
    await rig.executor.step()
    assert len(rig.calls()) == 2
    assert zone_state(rig, MV_ZONE_2).override_c is None


async def test_without_myvaillant_a_zone_left_off_is_forgotten_after_the_automations_time(
    rig: Rig, pairing: PairingService, bridge_client: BridgeClient, tmp_path: Path
) -> None:
    # Forced to EEBUS while a zone stayed off: the app starts again on EEBUS and never sees the myVAILLANT zone
    # again. The life sign rested for good, the hint stayed, and the automation set the zone to auto after every
    # start of Home Assistant.
    rig.settings_hems(night_mode=PlannerMode.CONTROL)
    rig.plan_night(lambda _index: True)
    await rig.executor.step()
    await eventually(lambda: rig.zone(MV_ZONE_2).mode == "off")
    await rig.settle()
    eebus = WriteGate(bridge_client, pairing, rig.device, rig.settings, rig.log)
    assert eebus.connection is Connection.EEBUS
    again = ZoneExecutor(
        cast(HemsService, FakeHems()), eebus, rig.device, rig.settings, rig.log, tmp_path, clock=rig.clock
    )

    await again.step()
    rig.later(20)
    await again.step()
    # Long enough for the automation (15 min).
    assert again.status().lifesign_at is None
    assert again.sensors()[0].attributes["ausgeschaltet"] == [MV_ZONE_2]

    rig.later(15)
    await again.step()

    assert again.status().lifesign_at == rig.clock.now
    assert again.sensors()[0].attributes["ausgeschaltet"] == []
    hems_log = await messages(rig.log, LogCategory.HEMS)
    assert any("ohne myVAILLANT nicht mehr zu sehen" in message for message in hems_log)


# --- the cloud budget ------------------------------------------------------------------------------


async def test_the_budget_warns_once_stops_at_the_limit_and_starts_again_the_next_day(
    tmp_path: Path, settings_store: SettingsStore, log_store: LogStore
) -> None:
    clock = Clock()
    settings_store.update(lambda current: replace(current, hems=replace(current.hems, cloud_commands_max=10)))
    budget = CloudBudget(tmp_path, settings_store, log_store, clock=clock)

    for _ in range(8):
        budget.count()
    assert budget.status().level is BudgetLevel.WARNING
    assert budget.allows(fallback=False)
    budget.count()
    budget.count()
    assert budget.status().level is BudgetLevel.FULL
    assert not budget.allows(fallback=False)
    assert budget.allows(fallback=True)
    found = [message for message in await messages(log_store, LogCategory.HEMS) if "myVAILLANT" in message]
    assert len(found) == 2

    # Kept over a restart on the same day.
    again = CloudBudget(tmp_path, settings_store, log_store, clock=clock)
    assert again.status().sent == 10
    clock.now += timedelta(days=1)
    assert again.status().sent == 0
    assert again.level is BudgetLevel.OK
