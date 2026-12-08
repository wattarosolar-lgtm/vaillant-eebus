"""The zone executor (1.5.0, plan-1.5.0-zonen.md F0/F1): carries the plan out at the heat pump.

The planner (rules.py) decides a shift per zone and hour; this module turns it
into commands through the write gate, the only way to the heat pump:

- quick veto (F0): the zone in auto gets program value + shift until the next
  planned change (1-4 h), renewed 10 min before its end, changed at most every
  min_interval_min, ended at once when the shift is back to 0. Only the parts of
  functions on "Steuern" are sent; the parts on "Vorschau" are logged as "würde".
- floor heating off/auto (F1): off after the heat pump stood still a minute
  (not in frost protection, not with a cold room, not at the daily limit, not
  within 5 min of the last auto), auto at once when it runs.
- outside changes: someone else changing a zone's setpoint, mode or quick veto
  (myVAILLANT, the controller, the app's own UI) gets the zone a rest until the
  next planned change, at most 3 h. Two outside off/auto switches of the floor
  zone in step with the heat pump on one day stop F1: the user's automation
  probably still runs.
- night (F3): in the night window the zones go off ("Aus") when the plan's hour
  says so, back to auto when it no longer does; F1 leaves a zone switched off
  for the night alone. The minimum power is a quick veto like F0 (part NIGHT).
- fallback: stage off/preview, demo, stopping the app -> only its own quick
  vetos are ended and only the zones it switched off go back to auto. A quick
  veto ends by itself (at most 4 h); a zone left off is caught by the Home
  Assistant automation of the life sign (automation()). Before demo mode the
  passes are held until it applies; a zone still off when demo mode is forced
  lets the life sign rest, so that the automation sets it back. A zone stays
  the executor's while an own mode command may still be on its way (the cloud
  shows the old mode for a while).

Nothing is sent in demo mode, without the connection myVAILLANT, with the zone
or its program value unknown, or while the heat pump is not reachable.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import tempfile
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from vaillant_eebus.cloud_budget import BudgetStatus
from vaillant_eebus.ha_export import PREFIX, Sensor
from vaillant_eebus.hems.config import Function, HemsSettings, PlannerMode, ZoneConfig
from vaillant_eebus.hems.forecast import hour_start
from vaillant_eebus.hems.night import window_at
from vaillant_eebus.hems.rules import Part, Plan, PlanHour, ZoneHour, shift_of
from vaillant_eebus.hems.service import HemsService
from vaillant_eebus.log_store import LogCategory, LogStore
from vaillant_eebus.settings import Connection, OperatingMode, SettingsStore
from vaillant_eebus.state import HeatPumpState, StateHub, Zone
from vaillant_eebus.write_gate import (
    Command,
    Control,
    EndZoneOverride,
    SetZoneMode,
    SetZoneOverride,
    SetZoneSetpoint,
    Source,
    WriteGate,
    WriteNotExecuted,
    WriteOutcomeUnknown,
    WriteRejected,
    WriteResult,
)

_LOGGER = logging.getLogger(__name__)

STATE_FILE = "zone_control.json"
LIFESIGN_ENTITY = f"sensor.{PREFIX}zones_lifesign"
# A pass at least this often, also without news (renewals, end of a rest, the life sign).
PASS_EVERY = 60.0
# Quick veto: how long, and how long before its end it is renewed.
OVERRIDE_MIN_H = 1
OVERRIDE_MAX_H = 4
RENEW_BEFORE = timedelta(minutes=10)
# An outside change gets the zone a rest until the next planned change, at most this long.
REST_MAX = timedelta(hours=3)
# Ending a quick veto this much before its end is someone else's doing, not its expiry.
EXPIRY_SLACK = timedelta(minutes=2)
# F1: off at the earliest this long after the zone went back to auto.
ZONE1_OFF_GAP = timedelta(minutes=5)
# F1: outside off/auto switches in step with the heat pump per day that stop it.
AUTOMATION_SWITCHES = 2
# After a refused or failed command the same zone waits this long.
RETRY_AFTER = timedelta(minutes=5)
# Commands of a zone without an answer again and again (unknown outcome): each next attempt waits twice as long,
# from RETRY_AFTER up to this (re-review 1.5.0, N-13).
UNKNOWN_WAIT_MAX = timedelta(minutes=30)
# Stopping: at most this long for ending the quick vetos and setting zones back to auto.
RELEASE_TIMEOUT_S = 15.0
# Giving back right after an own command: the gate's few seconds between two commands of a zone are waited for once
# (re-review 1.5.0, N-15).
RATE_WAIT_MAX_S = 6.0
ACTIONS_KEPT = 30
# The plan counts only when it was made in the hour now and is at most this old (made every 15 min): a plan from
# before the hour holds that hour as planned, not as the live night control decides it (review 1.5.0, H-1/H-2).
PLAN_FRESH = timedelta(minutes=30)
# When the newest plan is older than this (none since the start), the executor gives its zones back (planning fails,
# no forecast ...). Measured at the plan, not at the last pass: after the heat pump was out of reach, the first pass
# of an hour waits for its plan (re-review 1.5.0, N-16). Between two quarters: one failed planning is no loss.
PLAN_LOST = timedelta(minutes=40)
# An own mode command the zone does not show yet counts as on its way at least this long: the cloud may show the
# old mode for a while (longer than the gate follows a command), and after a restart the gate knows nothing of it
# (review 1.5.0, H-4).
MODE_SETTLE = timedelta(minutes=3)
# While the zones are handed back before demo mode no pass sends; at the latest after this the hold ends anyway.
HOLD_MAX = timedelta(minutes=10)
# Without myVAILLANT (EEBUS) the executor never sees its zones again: a zone it left off is the Home Assistant
# automation's (it acts after 15 min of silence); after this long the executor forgets it, and the life sign goes on
# (short review 1.5.0).
UNSEEN_FORGET = timedelta(minutes=30)

# Which function's stage decides about a part of the shift. Defrost and store (block operation, 1.7.0) are not
# carried out yet.
PART_FUNCTION = {
    Part.FLOW: Function.FLOW,
    Part.AHEAD: Function.FLOW,
    Part.WARM: Function.FLOW,
    Part.NIGHT: Function.NIGHT,
}

MODE_NAMES = {"off": "Aus", "auto": "Auto", "on": "Ein"}
WAITING_MODE = "wartet, bis myVAILLANT die Betriebsart bestätigt"
NBSP = "\u00a0"
MINUS = "\u2212"


@dataclass(frozen=True, slots=True)
class Action:
    at: datetime
    text: str
    # True: sent to the heat pump; False: would have been sent (preview).
    sent: bool


@dataclass(frozen=True, slots=True)
class ZoneState:
    zone_id: str
    label: str
    # The executor's own quick veto: value, end, shift.
    override_c: float | None
    override_until: datetime | None
    shift_k: float
    # The executor switched the zone off (F1, or F3 for the night).
    off: bool
    night_off: bool
    rest_until: datetime | None
    rest_reason: str | None
    # Why nothing is sent right now, if anything keeps it from it.
    waiting: str | None
    # What preview would have set now.
    preview_shift_k: float | None


@dataclass(frozen=True, slots=True)
class ControlStatus:
    # Sends at all: live mode, myVAILLANT, some function on "Steuern".
    live: bool
    problems: list[str]
    budget: BudgetStatus | None
    zones: list[ZoneState]
    zone1_halted: bool
    automation_switches_today: int
    actions: list[Action]
    lifesign_entity: str
    lifesign_at: datetime | None


@dataclass
class _Simulated:
    """What preview would have set (nothing is sent)."""

    override_c: float | None = None
    override_until: datetime | None = None
    shift_k: float = 0.0
    changed_at: datetime | None = None


@dataclass
class _Zone:
    override_c: float | None = None
    override_until: datetime | None = None
    shift_k: float = 0.0
    changed_at: datetime | None = None
    off: bool = False
    # The mode the executor sent last (until the zone shows it) and when it went out; when the zone last went to
    # auto.
    mode_sent: str | None = None
    mode_at: datetime | None = None
    auto_at: datetime | None = None
    rest_until: datetime | None = None
    rest_reason: str | None = None
    retry_at: datetime | None = None
    # Commands in a row without an answer (unknown outcome).
    unknown: int = 0
    waiting: str | None = None
    # The night gave the zone back before the window's end (a room at its loss, humidity, frost): F1 does not
    # switch it off again before this (re-review 1.5.0, N-12).
    night_on_until: datetime | None = None
    # The time program's value (the setpoint in auto without a quick veto).
    program_c: float | None = None
    # The last state seen: mode, quick veto running, its value.
    seen: tuple[str | None, bool, float | None] | None = None
    preview: _Simulated = field(default_factory=_Simulated)
    # F1 in preview: what it would have set last.
    preview_mode: str | None = None
    # F3 switched the zone off for the night (F1 leaves it alone); in preview: would have.
    night_off: bool = False
    preview_night_off: bool = False


class ZoneExecutor:
    def __init__(
        self,
        hems: HemsService,
        gate: WriteGate,
        state: StateHub,
        settings: SettingsStore,
        log: LogStore,
        data_dir: Path,
        *,
        zone: tzinfo = UTC,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._hems = hems
        self._gate = gate
        self._state = state
        self._settings = settings
        self._log = log
        self._path = data_dir / STATE_FILE
        self._zone = zone
        self._clock = clock
        self._zones: dict[str, _Zone] = {}
        self._actions: list[Action] = []
        self._problems: list[str] = []
        self._zone1_halted = False
        self._automation: tuple[date, int] | None = None
        self._alive_at: datetime | None = None
        self._started_at = clock()
        # Whether the zones were given back for want of a plan.
        self._plan_lost = False
        # Set by release(hold=True) before demo mode: passes only watch until the mode switched (review 1.5.0, M-12).
        self._held_at: datetime | None = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._load()
        hems.on_update(self.wake)
        hems.set_control_status(self.status)
        gate.on_sent(self._sent)

    def wake(self) -> None:
        self._wake.set()

    # --- loop ----------------------------------------------------------------------------

    async def run(self) -> None:
        try:
            while True:
                try:
                    await self.step()
                except Exception:
                    # A fault must not stop the app; the life sign then stops.
                    _LOGGER.exception("The zone executor failed")
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(PASS_EVERY):
                        await self._wake.wait()
                self._wake.clear()
        finally:
            self._save()
            await _despite_cancellation(self.release("Die App stoppt"))

    async def step(self) -> None:
        """One pass: watch the zones for outside changes, then decide and send."""
        async with self._lock:
            now = self._clock()
            heat_pump = self._state.current
            self._problems = []
            held = self._holding(now)
            if heat_pump is None or not heat_pump.available or not heat_pump.connected:
                self._problems.append("Die Wärmepumpe ist nicht erreichbar; der Planer sendet nichts.")
                self._live(now)
                return
            hems = self._settings.current.hems
            if self._wants_control(hems) and not self._can_send():
                if self._gate.connection is not Connection.MYVAILLANT:
                    self._problems.append(
                        "„Steuern“ der Zonen braucht die Anbindung myVAILLANT; es bleibt bei Vorschau."
                    )
                else:
                    self._problems.append("Im Demo-Betrieb sendet der Planer nichts; er zeigt, was er senden würde.")
            for zone in heat_pump.zones:
                self._observe(self._zones.setdefault(zone.id, _Zone()), zone, heat_pump, now)
            if held:
                # The zones were handed back for demo mode: nothing is sent until it applies (review 1.5.0, M-12).
                self._problems.append(
                    "Die Zonen sind zurückgegeben; bis der Demo-Betrieb gilt, sendet der Planer nichts."
                )
                self._live(now)
                self._save()
                return
            plan, lost = self._usable_plan(now)
            for zone in heat_pump.zones:
                record = self._zones[zone.id]
                record.waiting = None
                hour = _zone_hour(plan, zone.id, now)
                # Without the zone in a usable plan nothing is decided from the plan (unknown is not "no
                # shift"); only when it is lost for good the zones go back to their own control.
                known = hour is not None or lost
                switched = await self._night_mode(zone, record, hems, hour, known, now)
                if not switched:
                    # A zone switched off or back now: its quick veto waits for the next pass.
                    await self._quick_veto(zone, record, hems, hour, known, plan, now)
                await self._preview_quick_veto(zone, record, hems, hour, known, now)
            await self._zone1(heat_pump, hems, now)
            self._live(now)
            self._save()

    def _holding(self, now: datetime) -> bool:
        """A hold of release(hold=True) lasts until demo mode applies (or resume(), at the latest HOLD_MAX)."""
        if self._held_at is not None and (self._gate.mode is not OperatingMode.LIVE or now - self._held_at > HOLD_MAX):
            self._held_at = None
        return self._held_at is not None

    def _live(self, now: datetime) -> None:
        """Renew the life sign - not while zones the executor switched off are still off and it can no longer send
        (demo mode, not myVAILLANT): then the Home Assistant automation of the life sign sets them back to auto
        (review 1.5.0, M-13)."""
        self._forget_unseen(now)
        left = self._left_off()
        if left:
            names = ", ".join(left)
            self._problems.append(
                f"Von der App ausgeschaltet und noch aus: {names}. Im Demo-Betrieb (oder ohne myVAILLANT) stellt die "
                "App sie nicht zurück; das Lebenszeichen ruht, damit die Automation „Zonen auf Auto, wenn die App "
                "schweigt“ sie auf Auto stellt."
            )
            return
        self._alive_at = now

    def _forget_unseen(self, now: datetime) -> None:
        """Without myVAILLANT the zones the executor left off are forgotten once the life sign rested UNSEEN_FORGET:
        otherwise it rested for good, the hint stayed, and the automation set the zones to auto after every start of
        Home Assistant."""
        if self._gate.connection is Connection.MYVAILLANT:
            return
        if now - (self._alive_at or self._started_at) < UNSEEN_FORGET:
            return
        forgotten = [zone_id for zone_id, record in self._zones.items() if record.off]
        for zone_id in forgotten:
            record = self._zones[zone_id]
            record.off = record.night_off = False
            record.mode_sent = None
            self._log.add(
                LogCategory.HEMS,
                f"{self._label(zone_id)}: von der App ausgeschaltet und ohne myVAILLANT nicht mehr zu sehen. Die "
                "App führt sie nicht mehr als ausgeschaltet; bitte prüfen, ob sie wieder auf Auto steht (Automation "
                "„Zonen auf Auto, wenn die App schweigt“).",
                problem=True,
            )
        if forgotten:
            self._save()

    def _left_off(self) -> list[str]:
        """The zones the executor switched off while it cannot send (their labels)."""
        if self._can_send():
            return []
        return [self._label(zone_id) for zone_id, record in self._zones.items() if record.off]

    def _label(self, zone_id: str) -> str:
        zone = self._zone_now(zone_id)
        return zone.label if zone is not None else zone_id

    def _zone_now(self, zone_id: str) -> Zone | None:
        heat_pump = self._state.current
        return next((zone for zone in heat_pump.zones if zone.id == zone_id), None) if heat_pump is not None else None

    def _mode_unsure(self, zone_id: str, record: _Zone, now: datetime) -> bool:
        """An own mode command may still be on its way: the gate follows it, or it went out less than MODE_SETTLE ago
        and the zone does not show it yet (the cloud may show the old mode for a while; after a restart the gate
        knows nothing). Until then the zone's mode says nothing about whether it is still the executor's (review
        1.5.0, H-4)."""
        if self._gate.settling(Control.ZONE_MODE, zone_id):
            return True
        if record.mode_sent is None or record.mode_at is None or now - record.mode_at >= MODE_SETTLE:
            return False
        zone = self._zone_now(zone_id)
        return zone is None or zone.mode != record.mode_sent

    def _override_unsure(self, zone_id: str, record: _Zone, now: datetime) -> bool:
        """An own quick veto the zone does not show yet may still be on its way: the gate follows it, or it was set
        less than MODE_SETTLE ago (the cloud may show the state from before for a while; after a restart the gate
        knows nothing). Until then a zone without quick veto says nothing about it (short review 1.5.0, as H-4 for
        the mode)."""
        if self._gate.settling(Control.ZONE_SETPOINT, zone_id):
            return True
        return record.changed_at is not None and now - record.changed_at < MODE_SETTLE

    def _usable_plan(self, now: datetime) -> tuple[Plan | None, bool]:
        """The plan to carry out now (made in this hour, fresh), and whether planning has stalled: the newest plan is
        older than PLAN_LOST, or there was none for that long since the start."""
        plan = self._hems.plan
        if plan is not None and hour_start(now) <= plan.created_at and now - plan.created_at <= PLAN_FRESH:
            if self._plan_lost:
                self._plan_lost = False
                self._log.add(LogCategory.HEMS, "Zonensteuerung: wieder ein aktueller Plan.")
            return plan, False
        since = plan.created_at if plan is not None else self._started_at
        lost = now - since > PLAN_LOST
        if lost and self._wants_control(self._settings.current.hems):
            # Only worth a word while something is on "Steuern" (switched off, the energy management makes no plan).
            self._problems.append(
                f"Seit {since.astimezone(self._zone):%H:%M} Uhr kein aktueller Plan: der Planer gibt seine Zonen "
                "zurück und sendet sonst nichts."
            )
            if not self._plan_lost:
                self._plan_lost = True
                self._log.add(
                    LogCategory.HEMS,
                    "Zonensteuerung: kein aktueller Plan mehr; eigene Quick-Vetos enden, ausgeschaltete Zonen gehen "
                    "auf Auto.",
                    problem=True,
                )
        return None, lost

    async def release(self, why: str, *, hold: bool = False) -> list[str]:
        """Give the zones back: end the own quick vetos, own off -> auto. At most RELEASE_TIMEOUT_S.

        Returns the labels of the zones the executor switched off and that are not back to auto yet: refused, or an
        own mode command still on its way (a quick veto ends by itself). Waits for a pass that is sending right now,
        so its command is given back too. hold: from now on no pass sends until demo mode applies or resume() is
        called - the room control hands its thermostats back meanwhile (review 1.5.0, M-12).
        """
        if self._gate.mode is not OperatingMode.LIVE:
            return []
        if hold:
            self._held_at = self._clock()
        try:
            async with asyncio.timeout(RELEASE_TIMEOUT_S), self._lock:
                self._reconcile_off(self._clock())
                owned = [
                    (zone_id, record)
                    for zone_id, record in self._zones.items()
                    if record.override_c is not None or record.off
                ]
                for zone_id, record in owned:
                    if record.override_c is not None:
                        end = EndZoneOverride(zone_id=zone_id)
                        await self._send(zone_id, record, end, f"{why}: Quick-Veto beendet", patient=True)
                    if record.off:
                        auto = SetZoneMode(zone_id=zone_id, mode="auto")
                        await self._send(zone_id, record, auto, f"{why}: Auto", patient=True)
                        record.night_off = record.night_off and record.off
        except TimeoutError:
            _LOGGER.warning("Giving the zones back took too long")
        self._save()
        return [self._label(zone_id) for zone_id, record in self._zones.items() if record.off]

    def resume(self) -> None:
        """End the hold of release(hold=True): demo mode did not come (refused or failed)."""
        if self._held_at is not None:
            self._held_at = None
            self.wake()

    def _reconcile_off(self, now: datetime) -> None:
        """Zones the executor switched off that are visibly back (no own mode command on its way) are no longer its
        own."""
        heat_pump = self._state.current
        for zone in heat_pump.zones if heat_pump is not None else []:
            record = self._zones.get(zone.id)
            if (
                record is not None
                and record.off
                and zone.mode is not None
                and zone.mode != "off"
                and not self._mode_unsure(zone.id, record, now)
            ):
                record.off = record.night_off = False
                record.mode_sent = None

    # --- watching ---------------------------------------------------------------------------

    def _observe(self, record: _Zone, zone: Zone, heat_pump: HeatPumpState, now: datetime) -> None:
        value = zone.setpoint.value if zone.override and zone.setpoint is not None else None
        seen = (zone.mode, zone.override, value)
        before, record.seen = record.seen, seen
        settling = self._gate.settling(Control.ZONE_SETPOINT, zone.id) or self._gate.settling(
            Control.ZONE_MODE, zone.id
        )
        program = zone.mode == "auto" and not zone.override and not zone.setback and zone.setpoint is not None
        if program and not settling and record.override_c is None:
            # Not while a value of the executor settles: the integration may show it before the quick veto.
            assert zone.setpoint is not None
            record.program_c = zone.setpoint.value
        if zone.mode == "auto" and (before is None or before[0] != "auto"):
            record.auto_at = now
        if before is None:
            # The first state after a start: what was owned and is gone is no longer owned - unless an own command
            # may still be on its way and the cloud shows the state from before meanwhile (review 1.5.0, H-4; for
            # the quick veto: short review 1.5.0).
            if record.override_c is not None and not zone.override and not self._override_unsure(zone.id, record, now):
                record.override_c, record.override_until, record.shift_k = None, None, 0.0
            if record.off and zone.mode != "off" and not self._mode_unsure(zone.id, record, now):
                record.off = record.night_off = False
            return
        # A mode the executor (or the UI) sent and the zone now shows is its own, also after the settling.
        own_mode = zone.mode == record.mode_sent
        if not settling and own_mode:
            record.mode_sent = None
            if record.unknown:
                # The zone shows what was sent: an answer after all, no more waiting for the next attempt.
                record.unknown, record.retry_at = 0, None
            if zone.mode != "off":
                # The own way back arrived (also after an unknown outcome).
                record.off = record.night_off = False
        if settling or seen == before:
            return
        mode, override, _ = before
        outside: str | None = None
        if zone.override and not override and record.override_c is None:
            outside = f"Quick-Veto {_celsius(value)} von außen"
        elif zone.override and override and value != before[2] and not _same(value, record.override_c):
            outside = f"Quick-Veto auf {_celsius(value)} von außen"
        elif not zone.override and override and record.override_c is not None:
            # Switched off (F1) also ends the quick veto: not someone else's doing.
            ended_early = (
                zone.mode == "auto" and record.override_until is not None and now < record.override_until - EXPIRY_SLACK
            )
            record.override_c, record.override_until, record.shift_k = None, None, 0.0
            if ended_early:
                outside = "Quick-Veto von außen beendet"
        if zone.mode != mode and not own_mode:
            if record.off and zone.mode != "off":
                record.off = record.night_off = False
            outside = self._outside_mode(zone, mode, heat_pump, now) or outside
        if outside is not None:
            self._rest(zone, record, outside, now)

    def _outside_mode(self, zone: Zone, before: str | None, heat_pump: HeatPumpState, now: datetime) -> str | None:
        """An outside mode change: a hand change, or the user's automation switching the floor zone."""
        text = f"Betriebsart {MODE_NAMES.get(str(before), before)} → {MODE_NAMES.get(str(zone.mode), zone.mode)}"
        hems = self._settings.current.hems
        floor = zone.id == self._hems.floor_zone()
        switch = {before, zone.mode} == {"off", "auto"}
        if floor and switch and hems.effective(Function.ZONE1) is not PlannerMode.CONTROL:
            # The user's automation still switches the floor zone, as it should until F1 steers.
            return None
        if floor and switch and self._in_step(zone.mode, heat_pump):
            today = now.astimezone(self._zone).date()
            count = self._automation[1] + 1 if self._automation and self._automation[0] == today else 1
            self._automation = (today, count)
            if count >= AUTOMATION_SWITCHES and not self._zone1_halted:
                self._zone1_halted = True
                self._log.add(
                    LogCategory.HEMS,
                    f"{zone.label} wurde heute {count}-mal im Takt der Wärmepumpe von außen geschaltet. Läuft die "
                    "Automation noch? „Zone 1 Aus/Auto“ hält an, bis die Stufe neu gewählt wird.",
                    problem=True,
                )
        return text

    def _in_step(self, mode: str | None, heat_pump: HeatPumpState) -> bool:
        power = heat_pump.measurements.get("power_consumption")
        if power is None:
            return False
        below = power.value < self._settings.current.hems.zone1_threshold_w
        return (mode == "off") == below

    def _rest(self, zone: Zone, record: _Zone, why: str, now: datetime) -> None:
        until = now + REST_MAX
        hems = self._settings.current.hems
        upcoming = self._next_change(zone.id, self._parts(hems, preview=True), now)
        if upcoming is not None:
            until = min(until, upcoming)
        night_end = self._night_end(zone.id, hems, now)
        if night_end is not None:
            # A hand change in the night window ends the night for this zone (review 1.5.0, M-6).
            until = max(until, night_end)
        record.rest_until, record.rest_reason = until, why
        local = until.astimezone(self._zone)
        self._log.add(
            LogCategory.HEMS, f"{zone.label}: {why}. Der Planer lässt die Zone bis {local:%H:%M} Uhr in Ruhe."
        )

    def _night_end(self, zone_id: str, hems: HemsSettings, now: datetime) -> datetime | None:
        """The end of the night window when the night (on "Steuern") has this zone now, else None."""
        if hems.effective(Function.NIGHT) is not PlannerMode.CONTROL:
            return None
        hour = _zone_hour(self._hems.plan, zone_id, now)
        if hour is None or not (hour.night or hour.off):
            return None
        bounds = window_at(now, hems.night_start, hems.night_end, self._zone)
        return bounds[1] if bounds is not None else None

    def _sent(self, command: Command, source: Source) -> None:
        """A command of the UI to a zone is a hand change (W6 too)."""
        if source is not Source.UI or not isinstance(
            command, SetZoneSetpoint | SetZoneOverride | EndZoneOverride | SetZoneMode
        ):
            return
        heat_pump = self._state.current
        zone = next((item for item in heat_pump.zones if item.id == command.zone_id), None) if heat_pump else None
        record = self._zones.setdefault(command.zone_id, _Zone())
        if isinstance(command, EndZoneOverride):
            record.override_c, record.override_until, record.shift_k = None, None, 0.0
        if isinstance(command, SetZoneMode):
            record.off = False
            record.mode_sent = command.mode
        if zone is not None:
            self._rest(zone, record, "in der App von Hand geändert", self._clock())

    # --- quick veto (F0) ---------------------------------------------------------------------

    async def _quick_veto(
        self,
        zone: Zone,
        record: _Zone,
        hems: HemsSettings,
        hour: ZoneHour | None,
        known: bool,
        plan: Plan | None,
        now: datetime,
    ) -> None:
        parts = self._parts(hems, preview=False)
        if not parts and record.override_c is None:
            return
        if parts and not known:
            # The plan for this hour is not there yet (just after the hour, after a start): hold what is set.
            record.waiting = "wartet auf den Plan dieser Stunde"
            return
        config = hems.zone(zone.id)
        target = _target(hour, config, hems.step_k, parts) if parts else 0.0
        if target == 0.0:
            if record.override_c is None:
                return
            if not zone.override and not self._override_unsure(zone.id, record, now):
                record.override_c, record.override_until, record.shift_k = None, None, 0.0
            elif self._can_send() and not self._retrying(record, now):
                # Also while the zone does not show the own quick veto yet: it may still arrive (the cloud's echo)
                # and would then run on unseen for hours (short review 1.5.0).
                await self._send(zone.id, record, EndZoneOverride(zone_id=zone.id), "keine Verschiebung mehr")
            return
        if (why := self._blocked(zone, record, now)) is not None:
            record.waiting = why
            return
        assert record.program_c is not None
        program_c = record.program_c
        celsius = _within(round(program_c + target, 1), zone)
        reason = _reason(plan, now)
        if record.override_c is not None and record.shift_k == target:
            if record.override_until is not None and record.override_until - now <= RENEW_BEFORE:
                hours = self._hours(zone.id, parts, now)
                command = SetZoneOverride(zone_id=zone.id, celsius=celsius, hours=hours, base_c=program_c)
                if await self._send(zone.id, record, command, f"Quick-Veto erneuert{reason}"):
                    record.override_until = now + timedelta(hours=hours)
            return
        interval = timedelta(minutes=hems.min_interval_min)
        # The night's minimum power steps on its own rhythm (every 20 min, night.py), not the interval (M-3).
        night_step = hour is not None and Part.NIGHT in parts and Part.NIGHT in hour.parts
        # Up goes out at once (F2: a room lacks heat); down waits for the interval.
        if (
            target < record.shift_k
            and not night_step
            and record.changed_at is not None
            and now - record.changed_at < interval
        ):
            record.waiting = (
                f"Abstand: nächste Änderung ab {(record.changed_at + interval).astimezone(self._zone):%H:%M} Uhr"
            )
            return
        budget = self._gate.budget
        if budget is not None and not budget.allows(fallback=False):
            record.waiting = "Tagesgrenze der Befehle an myVAILLANT erreicht"
            return
        hours = self._hours(zone.id, parts, now)
        command = SetZoneOverride(zone_id=zone.id, celsius=celsius, hours=hours, base_c=program_c)
        if await self._send(zone.id, record, command, f"{_signed(target)} K{reason}"):
            record.override_c, record.override_until = celsius, now + timedelta(hours=hours)
            record.shift_k, record.changed_at = target, now

    async def _preview_quick_veto(
        self, zone: Zone, record: _Zone, hems: HemsSettings, hour: ZoneHour | None, known: bool, now: datetime
    ) -> None:
        """What the parts on "Vorschau" would send: logged, counted, never sent."""
        parts = self._parts(hems, preview=True)
        sim = record.preview
        if parts == self._parts(hems, preview=False):
            record.preview = _Simulated()
            return
        if not known:
            return
        config = hems.zone(zone.id)
        target = _target(hour, config, hems.step_k, parts) if parts else 0.0
        if sim.override_until is not None and now >= sim.override_until:
            record.preview = sim = _Simulated(changed_at=sim.changed_at)
        if target == 0.0:
            if sim.override_c is not None:
                await self._would(zone.id, EndZoneOverride(zone_id=zone.id))
                record.preview = _Simulated(changed_at=now)
            return
        if (
            zone.mode != "auto"
            or zone.setback
            or zone.override
            or record.program_c is None
            or self._resting(record, now)
        ):
            return
        program_c = record.program_c
        celsius = _within(round(program_c + target, 1), zone)
        if sim.override_c is not None and sim.shift_k == target:
            if sim.override_until is not None and sim.override_until - now <= RENEW_BEFORE:
                hours = self._hours(zone.id, parts, now)
                command = SetZoneOverride(zone_id=zone.id, celsius=celsius, hours=hours, base_c=program_c)
                if await self._would(zone.id, command):
                    sim.override_until = now + timedelta(hours=hours)
            return
        if (
            target < sim.shift_k
            and sim.changed_at is not None
            and now - sim.changed_at < timedelta(minutes=hems.min_interval_min)
        ):
            return
        hours = self._hours(zone.id, parts, now)
        command = SetZoneOverride(zone_id=zone.id, celsius=celsius, hours=hours, base_c=program_c)
        if await self._would(zone.id, command):
            record.preview = _Simulated(celsius, now + timedelta(hours=hours), target, now)

    def _blocked(self, zone: Zone, record: _Zone, now: datetime) -> str | None:
        if not self._can_send():
            return "sendet nicht (Demo oder ohne myVAILLANT)"
        if self._resting(record, now):
            assert record.rest_until is not None
            return f"in Ruhe bis {record.rest_until.astimezone(self._zone):%H:%M} Uhr ({record.rest_reason})"
        if zone.mode != "auto":
            return f"Quick-Veto nur im Auto-Betrieb (jetzt {MODE_NAMES.get(str(zone.mode), zone.mode)})"
        if zone.setback or record.program_c is None:
            return "Programmwert unbekannt (Absenkung im Zeitprogramm?): Zeitprogramm auf durchgehend Komfort stellen"
        if zone.override and record.override_c is None:
            return "eine fremde Übersteuerung läuft"
        if record.retry_at is not None and now < record.retry_at:
            return f"nach einem Fehler: neuer Versuch ab {record.retry_at.astimezone(self._zone):%H:%M} Uhr"
        return None

    @staticmethod
    def _retrying(record: _Zone, now: datetime) -> bool:
        return record.retry_at is not None and now < record.retry_at

    def _resting(self, record: _Zone, now: datetime) -> bool:
        if record.rest_until is not None and now >= record.rest_until:
            record.rest_until, record.rest_reason = None, None
        return record.rest_until is not None

    def _hours(self, zone_id: str, parts: frozenset[Part], now: datetime) -> int:
        """Until the next planned change, in whole hours, 1 to 4."""
        upcoming = self._next_change(zone_id, parts, now)
        if upcoming is None:
            return OVERRIDE_MAX_H
        hours = math.ceil((upcoming - now).total_seconds() / 3600)
        return max(OVERRIDE_MIN_H, min(OVERRIDE_MAX_H, hours))

    def _next_change(self, zone_id: str, parts: frozenset[Part], now: datetime) -> datetime | None:
        plan = self._hems.plan
        if plan is None:
            return None
        config = self._settings.current.hems.zone(zone_id)
        step = self._settings.current.hems.step_k
        current: tuple[float, bool] | None = None
        for hour in plan.hours:
            entry = next((item for item in hour.zones if item.zone_id == zone_id), None)
            if entry is None or hour.start + timedelta(hours=1) <= now:
                continue
            # Switching off or back for the night is a change too (review 1.5.0, M-6).
            state = (_target(entry, config, step, parts), entry.off and Part.NIGHT in parts)
            if current is None:
                current = state
            elif state != current:
                return hour.start
        return None

    # --- night off/auto (F3) ----------------------------------------------------------------------

    async def _night_mode(
        self, zone: Zone, record: _Zone, hems: HemsSettings, hour: ZoneHour | None, known: bool, now: datetime
    ) -> bool:
        """The zone off while the plan's hour now says so, back to auto when it no longer does.

        True when a mode command went out in this pass.
        """
        wanted = hour is not None and hour.off
        stage = hems.effective(Function.NIGHT)
        control = stage is PlannerMode.CONTROL and self._can_send()
        if not control:
            if (
                record.night_off
                and self._can_send()
                and await self._back_to_auto(zone, record, "Nacht steuert nicht", now)
            ):
                return True
            if stage is not PlannerMode.OFF and known and wanted != record.preview_night_off:
                mode = "off" if wanted else "auto"
                await self._would(zone.id, SetZoneMode(zone_id=zone.id, mode=mode))
                record.preview_night_off = wanted
            return False
        record.preview_night_off = False
        if not known:
            if record.night_off:
                record.waiting = "Nacht: wartet auf den Plan dieser Stunde"
            return False
        # While the cloud has not shown an own command yet (it may show the old mode for a while), the zone's mode
        # says nothing: the executor keeps the zone and decides once it settled (review 1.5.0, H-1).
        settling = self._gate.settling(Control.ZONE_MODE, zone.id)
        if wanted and not record.night_off:
            if self._resting(record, now) or self._retrying(record, now) or settling:
                return False
            if zone.mode == "off":
                if record.off:
                    # Switched off by F1 already: the night takes it over (and sets it back to auto at its end).
                    record.night_off = True
                return False
            if zone.mode != "auto":
                record.waiting = f"Nacht: {zone.label} steht auf {MODE_NAMES.get(str(zone.mode), zone.mode)}"
                return False
            budget = self._gate.budget
            if budget is not None and not budget.allows(fallback=False):
                record.waiting = "Tagesgrenze der Befehle an myVAILLANT erreicht"
                return False
            if await self._send(zone.id, record, SetZoneMode(zone_id=zone.id, mode="off"), "Nachtabsenkung"):
                record.night_off = True
                return True
        elif not wanted and record.night_off:
            bounds = window_at(now, hems.night_start, hems.night_end, self._zone)
            if bounds is not None:
                # Given back before the window's end (a room at its loss, humidity, frost): the zone needs heat, so
                # F1 does not switch it off again before the end (the night has priority; re-review 1.5.0, N-12).
                record.night_on_until = bounds[1]
            return await self._back_to_auto(zone, record, "Nacht zu Ende", now)
        return False

    async def _back_to_auto(self, zone: Zone, record: _Zone, why: str, now: datetime) -> bool:
        """A zone the executor switched off (night or F1) back to auto. It stays the executor's until it shows a
        mode other than off with no own mode command on its way: an auto with an unknown outcome or a cloud
        showing an old mode for a while must not leave it off without an owner (review 1.5.0, H-1 and H-4). True
        when a command went out."""
        if self._mode_unsure(zone.id, record, now):
            record.waiting = WAITING_MODE
            return False
        if zone.mode != "off":
            # Back, or the off never arrived (an outside change is handled in _observe).
            record.night_off = record.off = False
            record.mode_sent = None
            return False
        if self._retrying(record, now):
            assert record.retry_at is not None
            record.waiting = (
                f"Auto noch nicht bestätigt; neuer Versuch ab {record.retry_at.astimezone(self._zone):%H:%M} Uhr"
            )
            return False
        return await self._send(zone.id, record, SetZoneMode(zone_id=zone.id, mode="auto"), why)

    # --- floor heating off/auto (F1) ------------------------------------------------------------

    async def _zone1(self, heat_pump: HeatPumpState, hems: HemsSettings, now: datetime) -> None:
        zone_id = self._hems.floor_zone()
        zone = next((item for item in heat_pump.zones if item.id == zone_id), None)
        if zone is None:
            return
        record = self._zones.setdefault(zone.id, _Zone())
        if record.night_off:
            # Off for the night (F3): F1 does not switch it back on.
            return
        stage = hems.effective(Function.ZONE1)
        control = stage is PlannerMode.CONTROL and self._can_send() and not self._zone1_halted
        would = self._hems.zone1_would()
        if not control:
            if record.off and self._can_send():
                # The same way back as the night: not while its own off may still be on its way (review 1.5.0, H-4).
                await self._back_to_auto(zone, record, "F1 steuert nicht mehr", now)
            if stage is not PlannerMode.OFF and would is not None and would != record.preview_mode:
                if record.preview_mode is not None and self._gate.budget is not None:
                    self._gate.budget.count_would()
                record.preview_mode = would
            return
        record.preview_mode = None
        if self._resting(record, now) or would is None or self._gate.settling(Control.ZONE_MODE, zone.id):
            return
        if zone.mode not in ("off", "auto"):
            mode = MODE_NAMES.get(str(zone.mode), zone.mode)
            record.waiting = f"{zone.label} steht auf {mode}; F1 schaltet nur zwischen Aus und Auto"
            return
        if would == "auto" and zone.mode == "off":
            if self._retrying(record, now):
                # After a refusal or answers missing again and again (N-13).
                return
            if await self._send(zone.id, record, SetZoneMode(zone_id=zone.id, mode="auto"), "Wärmepumpe läuft"):
                # Whether the zone is still the executor's decides _send: an auto with an unknown outcome keeps it
                # until the zone shows auto (short review 1.5.0).
                record.auto_at = now
        elif would == "off" and zone.mode == "auto" and not self._hems.frost_active:
            if record.auto_at is not None and now - record.auto_at < ZONE1_OFF_GAP:
                return
            if record.night_on_until is not None and now < record.night_on_until:
                local = record.night_on_until.astimezone(self._zone)
                record.waiting = f"Die Nacht gab {zone.label} zurück; F1 schaltet sie bis {local:%H:%M} Uhr nicht aus"
                return
            budget = self._gate.budget
            if budget is not None and not budget.allows(fallback=False):
                record.waiting = "Tagesgrenze der Befehle an myVAILLANT erreicht"
                return
            if self._retrying(record, now):
                return
            if await self._send(zone.id, record, SetZoneMode(zone_id=zone.id, mode="off"), "Wärmepumpe steht"):
                record.off = True

    # --- sending -------------------------------------------------------------------------------

    async def _send(self, zone_id: str, record: _Zone, command: Command, why: str, *, patient: bool = False) -> bool:
        """Through the write gate; True when it went out (also with an unknown outcome) or the zone shows it.

        patient (giving back): the gate's few seconds between two commands of a zone are waited for once.
        """
        now = self._clock()
        before = (record.off, record.mode_sent, record.mode_at)
        # Decided before the own off is marked below: was an own mode command still on its way?
        unsure = isinstance(command, SetZoneMode) and self._mode_unsure(zone_id, record, now)
        if isinstance(command, SetZoneMode) and command.mode == "off":
            # Known as the executor's before the call: stopped or crashing meanwhile, the zone is still given
            # back and named in the life sign (review 1.5.0, H-3).
            record.off, record.mode_sent, record.mode_at = True, "off", now
        known = True
        try:
            result = await self._submit(command, patient=patient)
        except WriteOutcomeUnknown:
            sent, known = True, False
        except (WriteRejected, WriteNotExecuted) as err:
            record.off, record.mode_sent, record.mode_at = before
            record.retry_at = now + RETRY_AFTER
            _LOGGER.info("Planner command not sent: %s", err)
            return False
        else:
            sent = result.sent
            if not sent and result.mode is OperatingMode.LIVE and isinstance(command, SetZoneMode):
                record.off, record.mode_sent, record.mode_at = before
                if unsure:
                    # "Already set" - but the zone may show an old mode while an own command is on its way (or
                    # the gate compares with that command): nothing is given up before it settled (review 1.5.0,
                    # H-4).
                    record.waiting = WAITING_MODE
                    return False
                # Not sent because the zone already shows it.
                record.retry_at = None
                record.unknown = 0
                record.mode_sent = command.mode
                record.off = command.mode == "off"
                return True
            if not sent:
                record.off, record.mode_sent, record.mode_at = before
                record.retry_at = now + RETRY_AFTER
        if sent:
            record.retry_at = None
            if isinstance(command, SetZoneMode):
                record.mode_sent, record.mode_at = command.mode, now
                if known or command.mode == "off":
                    # An auto whose outcome is unknown keeps the zone the executor's until it shows auto.
                    record.off = command.mode == "off"
            if isinstance(command, EndZoneOverride):
                record.override_c, record.override_until, record.shift_k = None, None, 0.0
                record.changed_at = now
            self._remember(Action(now, f"{_describe(self._state.current, command)} ({why})", sent=True))
            if known:
                record.unknown = 0
            else:
                record.unknown += 1
                if record.unknown > 1:
                    # Again without an answer: the next attempt for the zone waits twice as long each time (5, 10,
                    # 20, 30 min), instead of one command every few minutes (re-review 1.5.0, N-13).
                    record.retry_at = now + min(UNKNOWN_WAIT_MAX, RETRY_AFTER * 2 ** (record.unknown - 2))
        return sent

    async def _submit(self, command: Command, *, patient: bool) -> WriteResult:
        waited = False
        while True:
            try:
                return await self._gate.submit(command, expected_mode=OperatingMode.LIVE, source=Source.PLANNER)
            except WriteRejected as err:
                wait = err.retry_after
                if waited or not patient or err.status != 429 or wait is None or wait > RATE_WAIT_MAX_S:
                    raise
            # Right after an own command of the zone (stopping, demo): once more after the gate's few seconds (N-15).
            waited = True
            await asyncio.sleep(wait)

    async def _would(self, zone_id: str, command: Command) -> bool:
        try:
            await self._gate.submit(command, source=Source.PLANNER, preview=True)
        except (WriteRejected, WriteOutcomeUnknown, WriteNotExecuted):
            return False
        if self._gate.budget is not None:
            self._gate.budget.count_would()
        self._remember(Action(self._clock(), _describe(self._state.current, command), sent=False))
        return True

    def _remember(self, action: Action) -> None:
        self._actions = [*self._actions, action][-ACTIONS_KEPT:]

    def _can_send(self) -> bool:
        return self._gate.mode is OperatingMode.LIVE and self._gate.connection is Connection.MYVAILLANT

    def _wants_control(self, hems: HemsSettings) -> bool:
        return any(hems.effective(function) is PlannerMode.CONTROL for function in Function)

    def _parts(self, hems: HemsSettings, *, preview: bool) -> frozenset[Part]:
        """The parts of the shift carried out: on "Steuern" (preview False) or on "Vorschau" and up."""
        if not preview and not self._can_send():
            return frozenset()
        wanted = (PlannerMode.PREVIEW, PlannerMode.CONTROL) if preview else (PlannerMode.CONTROL,)
        return frozenset(part for part, function in PART_FUNCTION.items() if hems.effective(function) in wanted)

    # --- status, life sign, automation ------------------------------------------------------------

    def status(self) -> ControlStatus:
        heat_pump = self._state.current
        labels = {zone.id: zone.label for zone in heat_pump.zones} if heat_pump is not None else {}
        budget = self._gate.budget
        today = self._clock().astimezone(self._zone).date()
        zones = [
            ZoneState(
                zone_id=zone_id,
                label=labels.get(zone_id, zone_id),
                override_c=record.override_c,
                override_until=record.override_until,
                shift_k=record.shift_k,
                off=record.off,
                night_off=record.night_off,
                rest_until=record.rest_until,
                rest_reason=record.rest_reason,
                waiting=record.waiting,
                preview_shift_k=record.preview.shift_k if record.preview.override_c is not None else None,
            )
            for zone_id, record in self._zones.items()
            if zone_id in labels
        ]
        return ControlStatus(
            live=self._can_send() and self._wants_control(self._settings.current.hems),
            problems=list(self._problems),
            budget=budget.status() if budget is not None else None,
            zones=zones,
            zone1_halted=self._zone1_halted,
            automation_switches_today=self._automation[1] if self._automation and self._automation[0] == today else 0,
            actions=list(reversed(self._actions)),
            lifesign_entity=LIFESIGN_ENTITY,
            lifesign_at=self._alive_at,
        )

    def resume_zone1(self) -> None:
        """The user chose the stage of F1 again: it no longer stops for the automation."""
        if self._zone1_halted:
            self._zone1_halted = False
            self._automation = None
            self._save()

    def sensors(self) -> list[Sensor]:
        """The life sign for the zones' emergency automation; reported whatever the export groups."""
        alive = self._alive_at
        hems = self._settings.current.hems
        budget = self._gate.budget
        return [
            Sensor(
                entity_id=LIFESIGN_ENTITY,
                state=alive.replace(second=0, microsecond=0).isoformat() if alive is not None else "unavailable",
                attributes={
                    "friendly_name": "Zonensteuerung Lebenszeichen",
                    "device_class": "timestamp",
                    "icon": "mdi:heart-pulse",
                    "stufe": hems.mode.value,
                    # The zones the app switched off, for the emergency automation.
                    "ausgeschaltet": sorted(zone_id for zone_id, record in self._zones.items() if record.off),
                    "quick_veto": sorted(
                        zone_id for zone_id, record in self._zones.items() if record.override_c is not None
                    ),
                    "befehle_heute": budget.status().sent if budget is not None else None,
                },
                always=True,
            )
        ]

    def automation(self) -> str:
        """The Home Assistant automation: zones the app switched off back to auto when it falls silent."""
        floor = self._hems.floor_zone()
        # Without a life sign (Home Assistant restarted, the app missing) it is unknown which zones the app
        # switched off: the floor zone (F1) and every zone the night may switch off (F3, review 1.5.0 N-3).
        zones = [floor] if floor is not None else []
        zones += [
            config.zone_id
            for config in self._settings.current.hems.zones
            if config.kind is not None and config.zone_id not in zones
        ]
        condition = (
            "{% set t = as_datetime(states('" + LIFESIGN_ENTITY + "'), none) %}\n"
            "          {{ t is none or (now() - t).total_seconds() > 900 }}"
        )
        lines = [
            'alias: "Vaillant EEBUS: Zonen auf Auto, wenn die App schweigt"',
            "description: >-",
            "  Erzeugt von der App Vaillant EEBUS. Kommt 15 min kein Lebenszeichen der Zonensteuerung, gehen die",
            "  Zonen, die die App ausgeschaltet hat, zurück auf Auto. Nach einem Neustart von Home Assistant",
            "  bekommt die App erst 15 min Zeit.",
            "mode: single",
            "triggers:",
            "  - trigger: template",
            "    value_template: >",
            "      " + condition.replace("\n          ", "\n      "),
            "  - trigger: homeassistant",
            "    event: start",
            "conditions:",
            "  - condition: template",
            "    value_template: >",
            "      " + condition.replace("\n          ", "\n      "),
            "actions:",
            "  - if:",
            "      - condition: template",
            "        value_template: \"{{ trigger.platform == 'homeassistant' }}\"",
            "    then:",
            '      - delay: "00:15:00"',
            "      - condition: template",
            "        value_template: >",
            "          " + condition,
            "  # Die Zonen, die die App ausgeschaltet hat (aus dem Lebenszeichen).",
            "  - variables:",
            "      aus: \"{{ state_attr('" + LIFESIGN_ENTITY + "', 'ausgeschaltet') }}\"",
            "  - if:",
            "      - condition: template",
            '        value_template: "{{ aus is not none }}"',
            "    then:",
            "      - repeat:",
            '          for_each: "{{ aus }}"',
            "          sequence:",
            "            - action: climate.set_hvac_mode",
            "              target:",
            '                entity_id: "{{ repeat.item }}"',
            "              data:",
            "                hvac_mode: auto",
            "    # Ohne Lebenszeichen (HA neu gestartet, die App fehlt): die Zonen, die die App schalten darf.",
            "    else:",
        ]
        if zones:
            lines += [
                "      - action: climate.set_hvac_mode",
                "        target:",
                "          entity_id:",
                *[f"            - {zone_id}" for zone_id in zones],
                "        data:",
                "          hvac_mode: auto",
            ]
        else:
            lines += ["      # Keine Zone eingestellt.", "      - stop: Keine Zone"]
        return "\n".join(lines) + "\n"

    # --- saving ------------------------------------------------------------------------------------

    def _save(self) -> None:
        payload = {
            "zones": {
                zone_id: {
                    "override_c": record.override_c,
                    "override_until": _iso(record.override_until),
                    "shift_k": record.shift_k,
                    "changed_at": _iso(record.changed_at),
                    "off": record.off,
                    "night_off": record.night_off,
                    "mode_sent": record.mode_sent,
                    "mode_at": _iso(record.mode_at),
                    "night_on_until": _iso(record.night_on_until),
                    "rest_until": _iso(record.rest_until),
                    "rest_reason": record.rest_reason,
                    "program_c": record.program_c,
                }
                for zone_id, record in self._zones.items()
            },
            "zone1_halted": self._zone1_halted,
            "automation": [self._automation[0].isoformat(), self._automation[1]] if self._automation else None,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=STATE_FILE, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    json.dump(payload, file)
                os.replace(tmp, self._path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError as err:
            _LOGGER.warning("Saving the zone control failed: %s", err)

    def _load(self) -> None:
        try:
            raw: Any = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as err:
            _LOGGER.warning("Reading the zone control failed: %s", err)
            return
        if not isinstance(raw, dict):
            return
        try:
            now = self._clock()
            for zone_id, item in (raw.get("zones") or {}).items():
                # An own mode command from just before the stop may still be on its way (review 1.5.0, H-4); an
                # older one says nothing any more.
                mode_at = _time(item.get("mode_at"))
                sent = item.get("mode_sent")
                recent = mode_at is not None and now - mode_at < MODE_SETTLE and sent in ("off", "auto")
                self._zones[str(zone_id)] = _Zone(
                    override_c=_float(item.get("override_c")),
                    override_until=_time(item.get("override_until")),
                    shift_k=float(item.get("shift_k") or 0.0),
                    changed_at=_time(item.get("changed_at")),
                    off=bool(item.get("off")),
                    night_off=bool(item.get("night_off")),
                    mode_sent=str(sent) if recent else None,
                    mode_at=mode_at if recent else None,
                    night_on_until=_time(item.get("night_on_until")),
                    rest_until=_time(item.get("rest_until")),
                    rest_reason=item.get("rest_reason") if isinstance(item.get("rest_reason"), str) else None,
                    program_c=_float(item.get("program_c")),
                )
            self._zone1_halted = bool(raw.get("zone1_halted"))
            automation = raw.get("automation")
            if isinstance(automation, list) and len(automation) == 2:
                self._automation = (date.fromisoformat(automation[0]), int(automation[1]))
        except (AttributeError, TypeError, ValueError) as err:
            _LOGGER.warning("The zone control file is invalid, ignored: %s", err)
            self._zones = {}


# --- helpers ---------------------------------------------------------------------------------


def _target(hour: ZoneHour | None, config: ZoneConfig, step: float, parts: frozenset[Part]) -> float:
    """The shift of the parts carried out; a zone switched off for the night (by the parts) has none."""
    if hour is None or (hour.off and Part.NIGHT in parts):
        return 0.0
    return shift_of(hour.parts, config, step, parts)


def _zone_hour(plan: Plan | None, zone_id: str, now: datetime) -> ZoneHour | None:
    hour = _plan_hour(plan, now)
    if hour is None:
        return None
    return next((item for item in hour.zones if item.zone_id == zone_id), None)


def _plan_hour(plan: Plan | None, now: datetime) -> PlanHour | None:
    if plan is None:
        return None
    current = hour_start(now)
    return next((hour for hour in plan.hours if hour.start == current), None)


def _reason(plan: Plan | None, now: datetime) -> str:
    hour = _plan_hour(plan, now)
    return f": {hour.reasons[0]}" if hour is not None and hour.reasons else ""


def _within(celsius: float, zone: Zone) -> float:
    setpoint = zone.setpoint
    if setpoint is None:
        return celsius
    return max(setpoint.min, min(setpoint.max, celsius))


def _same(value: float | None, other: float | None) -> bool:
    return value is not None and other is not None and abs(value - other) < 0.05


def _describe(heat_pump: HeatPumpState | None, command: Command) -> str:
    zone_id = getattr(command, "zone_id", "")
    label = next((zone.label for zone in heat_pump.zones if zone.id == zone_id), zone_id) if heat_pump else zone_id
    match command:
        case SetZoneOverride(celsius=celsius, hours=hours):
            return f"{label}: Quick-Veto {_celsius(celsius)} für {hours:g} h"
        case EndZoneOverride():
            return f"{label}: Quick-Veto beenden"
        case SetZoneMode(mode=mode):
            return f"{label}: Betriebsart {MODE_NAMES.get(mode, mode)}"
        case _:
            return label


def _celsius(value: float | None) -> str:
    return f"{value:.1f}{NBSP}°C".replace(".", ",") if value is not None else "?"


def _signed(value: float) -> str:
    text = f"{abs(value):g}".replace(".", ",")
    return f"+{text}" if value > 0 else f"{MINUS}{text}"


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _float(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


async def _despite_cancellation(work: Coroutine[Any, Any, object]) -> None:
    """Run work to its end even if the waiting task is cancelled again meanwhile (stopping the app)."""
    task = asyncio.create_task(work)
    while not task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(task)
