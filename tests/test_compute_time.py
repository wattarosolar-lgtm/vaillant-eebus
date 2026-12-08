"""Compute time on a Home Assistant Green (1.5.1): learning from 21 days of samples must stay linear.

The Green runs Python 8-12 times slower than a PC. In 1.5.0 the room model looked every sample up by listing the
whole series again; over 21 days of nine rooms that held the event loop for a minute on a PC. The new functions must
give exactly what the old ones gave (the old ones are kept here as the reference) and stay fast.
"""

from __future__ import annotations

import bisect
import math
import random
import sqlite3
import statistics
import time as time_module
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from vaillant_eebus.hems import room_model
from vaillant_eebus.hems.cycles import CycleTracker, lookup, value_at
from vaillant_eebus.hems.room_model import MAX_STEP, OVERSHOOT_WITHIN, STARTUP_MAX, Series, learn, values_at
from vaillant_eebus.hems.samples import DB_FILE, KEEP, SampleStore
from vaillant_eebus.rooms import regulation
from vaillant_eebus.rooms.regulation import CalmHour, calm_hours

T0 = datetime(2026, 11, 17, 0, 0, tzinfo=UTC)
STEP = timedelta(minutes=5)


# --- the old functions (1.5.0), as the reference --------------------------------------------------------------------


def old_at(series: Series, moment: datetime) -> float | None:
    times = [point[0] for point in series]
    index = bisect.bisect_right(times, moment) - 1
    if index < 0 or moment - series[index][0] > MAX_STEP:
        return None
    return series[index][1]


def old_values_at(series: Series, moments: Sequence[datetime]) -> list[float | None]:
    return [old_at(series, moment) for moment in moments]


def old_startups(times: Sequence[datetime], temps: Sequence[float], power: Series) -> list[float]:
    starts = []
    for index in range(1, len(power)):
        moment, watts = power[index]
        before_time, before = power[index - 1]
        paused = moment - before_time >= room_model.PAUSE_BEFORE_START
        if watts >= room_model.ON_W and before < room_model.ON_W and paused:
            starts.append(moment)
    result = []
    for start in starts:
        first = bisect.bisect_left(times, start)
        window = [i for i in range(first, len(times)) if times[i] - start <= STARTUP_MAX]
        if len(window) < 4:
            continue
        lowest = min(window, key=lambda i: temps[i])
        if lowest == window[-1] or temps[window[-1]] - temps[lowest] < 0.1:
            continue
        result.append((times[lowest] - start).total_seconds() / 60)
    return result


def old_overshoots(
    times: Sequence[datetime], temps: Sequence[float], valves: Sequence[float | None], setpoints: Sequence[float | None]
) -> list[float]:
    result = []
    for index in range(1, len(times)):
        before, now = valves[index - 1], valves[index]
        if before is None or now is None or not (before >= 50 and now <= room_model.NO_HEAT_VALVE):
            continue
        target = setpoints[index]
        if target is None:
            continue
        window = [temps[i] for i in range(index, len(times)) if times[i] - times[index] <= OVERSHOOT_WITHIN]
        excess = max(window) - target
        if excess > 0:
            result.append(excess)
    return result


def old_calm_hours(temperature: Series, setpoint: Series, valve: Series, outdoor: Series) -> list[CalmHour]:
    times = [moment for moment, _value in temperature]
    temps = [value for _moment, value in temperature]
    targets = [old_at(setpoint, moment) for moment in times]
    openings = [old_at(valve, moment) for moment in times]
    outside = [old_at(outdoor, moment) for moment in times]

    def near(index: int) -> bool:
        target = targets[index]
        return target is not None and abs(temps[index] - target) < regulation.CALM_K

    hours = []
    for run in room_model.segments(times, near):
        start = 0
        while start < len(run):
            first = times[run[start]]
            chunk = [index for index in run[start:] if times[index] - first < regulation.HOUR]
            if times[chunk[-1]] - first < regulation.HOUR - timedelta(minutes=10):
                break
            valves = [value for index in chunk if (value := openings[index]) is not None]
            outs = [value for index in chunk if (value := outside[index]) is not None]
            if len(valves) >= regulation.HOUR_SAMPLES and outs:
                hours.append(CalmHour(times[chunk[-1]], statistics.fmean(valves), statistics.fmean(outs)))
            start += len(chunk)
    return hours


# --- data like the plant's ------------------------------------------------------------------------------------------


def plant(days: float, *, seed: int = 1, gaps: bool = True) -> dict[str, list[tuple[datetime, float]]]:
    """Five-minute samples of one radiator room like the plant's: the zone off from midnight to 4:00 (the room cools,
    each night at another outside temperature), by day runs of 45 min and pauses of 30 min with the valve open while
    the heat pump runs; the power is stored only while it runs (a pause is a gap before the next start); now and then
    a sample or a few of them are missing."""
    rng = random.Random(seed)
    names = ("temperature", "outdoor", "power", "valve", "flow", "setpoint", "trv_setpoint", "zone_off")
    series: dict[str, list[tuple[datetime, float]]] = {name: [] for name in names}
    moment = T0
    end = T0 + timedelta(days=days)
    room = 21.0
    while moment < end:
        hours = (moment - T0).total_seconds() / 3600
        day, of_day = divmod(hours, 24)
        outdoor = -4.0 + 2.0 * (day % 5) + 1.5 * math.sin(of_day / 24 * 2 * math.pi)
        night = of_day < 4
        running = not night and int(hours * 60) % 75 < 45
        if night:
            room += -(room - outdoor) / 150.0 * 5 / 60
        else:
            room = 21.0 + 0.35 * math.sin(hours / 3) + rng.uniform(-0.02, 0.02)
        values: dict[str, float | None] = {
            "temperature": round(room, 3),
            "outdoor": round(outdoor, 1),
            "power": 700.0 + rng.uniform(-80, 80) if running else (15.0 if int(hours * 60) % 75 < 50 else None),
            "valve": 85.0 if running else 0.0,
            "flow": 34.0 if running else 26.0,
            "setpoint": 21.0,
            "trv_setpoint": 21.5,
            "zone_off": 1.0 if night else 0.0,
        }
        for name, value in values.items():
            if value is None or (gaps and rng.random() < 0.02):
                continue
            series[name].append((moment, value))
        moment += STEP
        if gaps and rng.random() < 0.003:
            moment += timedelta(minutes=rng.choice((15, 30, 45)))
    return series


def random_series(rng: random.Random) -> list[tuple[datetime, float]]:
    moment = T0 + timedelta(minutes=rng.randint(0, 30))
    series = []
    for _ in range(rng.randint(0, 120)):
        series.append((moment, round(rng.uniform(-5, 30), 1)))
        moment += timedelta(minutes=rng.choice((1, 5, 5, 5, 10, 13, 40)))
    return series


# --- A1: same results ------------------------------------------------------------------------------------------------


def test_values_at_gives_what_at_gave_for_every_moment() -> None:
    rng = random.Random(7)
    for _ in range(200):
        series = random_series(rng)
        moments = [T0 + timedelta(minutes=rng.randint(-20, 1500)) for _ in range(60)]
        # Moments before the first sample, on a sample, inside and beyond a gap, after the last one.
        moments += [moment for moment, _value in series] + [moment + MAX_STEP for moment, _value in series]
        moments += [moment + MAX_STEP + timedelta(seconds=1) for moment, _value in series]

        assert values_at(series, moments) == old_values_at(series, moments)
        assert [room_model.at(series, moment) for moment in moments[:20]] == old_values_at(series, moments[:20])


def test_startups_and_overshoots_count_only_their_window_as_before() -> None:
    for seed in range(5):
        series = plant(3, seed=seed)
        times = [moment for moment, _value in series["temperature"]]
        temps = [value for _moment, value in series["temperature"]]
        valves = values_at(series["valve"], times)
        setpoints = values_at(series["setpoint"], times)

        startups = room_model._startups(times, temps, series["power"])
        overshoots = room_model._overshoots(times, temps, valves, setpoints)

        assert startups and overshoots
        assert startups == old_startups(times, temps, series["power"])
        assert overshoots == old_overshoots(times, temps, valves, setpoints)


def test_the_room_model_learns_the_same_as_in_1_5_0(monkeypatch: pytest.MonkeyPatch) -> None:
    series = plant(6)
    new = learn(**series, kind="radiator")
    monkeypatch.setattr(room_model, "values_at", old_values_at)
    monkeypatch.setattr(room_model, "_startups", old_startups)
    monkeypatch.setattr(room_model, "_overshoots", old_overshoots)
    old = learn(**series, kind="radiator")

    assert new == old
    assert new.tau_h.learned and new.startup_min.learned and new.overshoot_k.learned


def test_calm_hours_are_the_same_as_in_1_5_0() -> None:
    for seed in range(5):
        series = plant(3, seed=seed)
        # A room close to its setpoint for long stretches (the long calm runs were the slow part).
        calm = [(moment, 21.0 + (value - 21.0) / 3) for moment, value in series["temperature"]]
        args = (calm, series["setpoint"], series["valve"], series["outdoor"])

        hours = calm_hours(*args)

        assert len(hours) > 20
        assert hours == old_calm_hours(*args)


# --- A5: fast enough for a Home Assistant Green ----------------------------------------------------------------------


def test_learning_a_room_from_21_days_takes_well_under_a_second() -> None:
    # 1.5.0: about 10 s per room on a PC (quadratic), minutes on the Green; linear it takes a few hundredths.
    series = plant(21, gaps=False)

    began = time_module.perf_counter()
    model = learn(**series, kind="radiator")
    hours = calm_hours(series["temperature"], series["setpoint"], series["valve"], series["outdoor"])
    took = time_module.perf_counter() - began

    assert model.tau_h.learned and hours
    assert took < 1.0


# --- A2: the heat pump's runs ----------------------------------------------------------------------------------------


def old_value_at(points: Series, moment: datetime) -> float | None:
    index = bisect.bisect_right([point[0] for point in points], moment) - 1
    if index < 0 or math.isnan(points[index][1]):
        return None
    return points[index][1]


def power_history(days: float) -> tuple[list[tuple[datetime, float]], list[tuple[datetime, float]]]:
    """Power every 2 min (the myVAILLANT rhythm) with runs, pauses, a gap now and then; outdoor every 2 min too."""
    power, outdoor = [], []
    moment = T0
    while moment < T0 + timedelta(days=days):
        minute = int((moment - T0).total_seconds() / 60)
        watts = 15.0 if minute % 65 >= 45 else 750.0
        power.append((moment, math.nan if minute % 997 < 4 else watts))
        outdoor.append((moment, round(2.0 + 4.0 * math.sin(minute / 1440 * 2 * math.pi), 1)))
        moment += timedelta(minutes=2)
    return power, outdoor


def test_the_outdoor_lookup_gives_what_value_at_gave() -> None:
    rng = random.Random(3)
    for _ in range(200):
        points = [(moment, math.nan if rng.random() < 0.1 else value) for moment, value in random_series(rng)]
        moments = [T0 + timedelta(minutes=rng.randint(-20, 1500)) for _ in range(60)]
        moments += [moment for moment, _value in points]
        outdoor_at = lookup(points)

        assert [outdoor_at(moment) for moment in moments] == [old_value_at(points, moment) for moment in moments]
        assert [value_at(points, moment) for moment in moments[:20]] == [
            old_value_at(points, moment) for moment in moments[:20]
        ]


def test_importing_ten_days_of_runs_after_a_start_is_quick(tmp_path: Path) -> None:
    power, outdoor = power_history(10)
    tracker = CycleTracker(tmp_path, clock=lambda: T0 + timedelta(days=10))

    began = time_module.perf_counter()
    tracker.import_history(power, outdoor)
    took = time_module.perf_counter() - began

    assert len(tracker.runs) > 200
    assert all(run.pieces for run in tracker.runs)
    assert took < 1.0


# --- A3: the sample database -----------------------------------------------------------------------------------------


def test_deleting_old_samples_uses_the_index_also_in_an_old_database(tmp_path: Path) -> None:
    # A database of 1.5.0 has only the index on (series, t); opening it adds the one on t.
    old = sqlite3.connect(tmp_path / DB_FILE)
    old.execute("CREATE TABLE samples (t INTEGER NOT NULL, series TEXT NOT NULL, value REAL NOT NULL)")
    old.execute("CREATE INDEX samples_series ON samples (series, t)")
    old.executemany("INSERT INTO samples VALUES (?, ?, ?)", [(stamp, "outdoor", 1.0) for stamp in range(1000)])
    old.commit()
    old.close()
    store = SampleStore(tmp_path)
    try:
        store.add(datetime.fromtimestamp(1000, UTC) + KEEP, {"outdoor": 2.0})
        db = store._connection()
        plan = db.execute("EXPLAIN QUERY PLAN DELETE FROM samples WHERE t < ?", (500,)).fetchall()
        rows = db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
    finally:
        store.close()

    assert any("samples_t" in str(step) for step in plan)
    assert rows == 1


def test_the_event_loop_reads_and_writes_samples_only_through_the_thread() -> None:
    # A synchronous read in the event loop (plan page) waited there for the lock while samples were written.
    source = Path(__file__).parents[1] / "backend" / "src" / "vaillant_eebus"
    calls = [
        f"{path.name}:{number}"
        for path in source.rglob("*.py")
        if path.name != "samples.py"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if ".samples.series(" in line or ".samples.add(" in line
    ]

    assert calls == []
