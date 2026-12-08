from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
import json

from .inventory import Device, current_boot, device_for, device_from
from .model import Bound, DomainError, Kind, Span
from .telemetry import Observation, measured


@dataclass(frozen=True)
class Segment:
    period: Span
    range_mw: Bound
    event_id: int
    generation: int

    def slice(self, span: Span) -> 'Segment | None':
        overlap = self.period.intersection(span)
        return Segment(overlap, self.range_mw, self.event_id, self.generation) if overlap else None

    def public(self) -> dict:
        return {'span': self.period.as_list(), 'range_mw': self.range_mw.as_list(),
                'event': self.event_id, 'boot': self.generation}


def spans_except(span: Span, taken: list[Span]) -> list[Span]:
    cursor = span.start
    result = []
    for part in sorted(taken):
        clipped = part.intersection(span)
        if clipped is None or clipped.end <= cursor:
            continue
        if clipped.start > cursor:
            result.append(Span(cursor, clipped.start))
        cursor = clipped.end
    if cursor < span.end:
        result.append(Span(cursor, span.end))
    return result


def known_boot_ends(db, device: str, known_at: int) -> dict[int, int]:
    rows = db.execute('SELECT generation,close_tick FROM boots WHERE device=? '
                      'AND close_tick IS NOT NULL AND close_tick<=?', (device, known_at))
    return {row['generation']: row['close_tick'] for row in rows}


def build_segments(samples: list[Observation], window: Span, hold: int, endings: dict[int, int]) -> list[Segment]:
    timeline = []
    per_boot = defaultdict(list)
    for observation in samples:
        per_boot[observation.generation].append(observation)
    for generation, rows in per_boot.items():
        rows.sort(key=lambda row: (row.local, row.event_id))
        for index, sample in enumerate(rows):
            if not sample.usable:
                continue
            after = rows[index+1] if index+1 < len(rows) else None
            start = max(window.start, sample.time.hi)
            end = min(window.end, sample.time.lo + hold, endings.get(generation, window.end))
            if after:
                end = min(end, after.time.lo)
            if start >= end:
                continue
            timeline.append(Segment(Span(start, end), sample.reading, sample.event_id, generation))
    return sorted(timeline, key=lambda part: (part.period.start, part.period.end, part.event_id))


def coverage(db, device: Device, port: int, kind: Kind, window: Span, known_at: int) -> list[Segment]:
    if port not in device.ports:
        raise DomainError('unknown-port', '这个物理通道没有登记', status=404)
    frames = measured(db, device.name, kind, window, known_at, port, device.sample_hold)
    return build_segments(frames, window, device.sample_hold, known_boot_ends(db, device.name, known_at))


def current_supply(db, tick: int, known_at: int) -> dict:
    capacity = []
    missing = []
    for row in db.execute("SELECT * FROM installations WHERE role='supply-meter' ORDER BY name").fetchall():
        device = device_from(row)
        boot = current_boot(db, device.name)
        if boot is None:
            missing.append(device.name)
            continue
        parts = coverage(db, device, device.ports[0], Kind.SUPPLY, Span(tick, tick+1), known_at)
        current = [piece for piece in parts if piece.generation == boot['generation']]
        if current:
            capacity.extend(current)
        else:
            missing.append(device.name)
    if not capacity:
        return {'range_mw': None, 'missing': missing, 'events': []}
    # Multiple meters witness the same bus. Use the minimum guaranteed capacity.
    low = min(piece.range_mw.lo for piece in capacity)
    high = max(piece.range_mw.hi for piece in capacity)
    return {'range_mw': [low, high], 'missing': missing, 'events': [piece.event_id for piece in capacity]}


def capacity_grid(db, window: Span) -> dict[int, dict]:
    available = db.execute('SELECT * FROM budgets WHERE start<? AND end>? ORDER BY id',
                           (window.end, window.start)).fetchall()
    grid = {}
    for t in range(window.start, window.end):
        active = [row for row in available if row['start'] <= t < row['end']]
        grid[t] = {'mw': min((row['lower_mw'] for row in active), default=0),
                   'upper_mw': max((row['upper_mw'] for row in active), default=0),
                   'forecast_ids': [row['id'] for row in active]}
    return grid


def timeline_account(segments: list[Segment], scope: Span) -> dict:
    clipped = [part for s in segments if (part := s.slice(scope)) is not None]
    changes = sorted({scope.start, scope.end, *(x for part in clipped for x in part.period.as_list())})
    gaps, contributions = [], []
    energy = Bound(0, 0)
    for first, last in zip(changes, changes[1:]):
        active = [part for part in clipped if part.period.start <= first and part.period.end >= last]
        if not active:
            gaps.append(Span(first, last))
            continue
        low = min(part.range_mw.lo for part in active)
        high = max(part.range_mw.hi for part in active)
        energy = energy.plus(Bound(low, high).scale(last-first))
        contributions.append({'span': [first,last], 'power_mw': [low,high],
                              'events': sorted(set(part.event_id for part in active))})
    covered = scope.length - sum(gap.length for gap in gaps)
    return {'window': scope.as_list(), 'covered_ticks': covered, 'complete': covered == scope.length,
            'missing': merge_adjacent(gaps), 'observed_energy_mj': energy.as_list(), 'points': contributions}


def merge_adjacent(values: list[Span]) -> list[list[int]]:
    result = []
    for span in sorted(values):
        if result and span.start <= result[-1][1]:
            result[-1][1] = max(result[-1][1], span.end)
        else:
            result.append(span.as_list())
    return result


def draw_devices(db, load, known_at: int) -> list[tuple[Device, int, int]]:
    bindings = db.execute('SELECT * FROM meter_bindings WHERE load=? AND attached_at<=? '
                          'ORDER BY device,port', (load.name, known_at)).fetchall()
    if not bindings:
        return [(device_for(db, load.device), load.port, 0)]
    return [(device_for(db, row['device']), row['port'], row['attached_at']) for row in bindings]


def measured_draw(db, load, window: Span, known_at: int) -> dict:
    segments = []
    witnesses = draw_devices(db, load, known_at)
    for device, port, attached_at in witnesses:
        start = max(attached_at, window.start)
        stop = min(window.end, known_at+1)
        if stop > start:
            segments.extend(coverage(db, device, port, Kind.DRAW, Span(start, stop), known_at))
    result = timeline_account(segments, window)
    result['sources'] = sorted({device.name for device, _, _ in witnesses})
    return result


def ratio_string(ticks: int, total: int) -> str:
    return str(Fraction(ticks, total)) if total else '0'
