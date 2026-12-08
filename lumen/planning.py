from collections import defaultdict
from dataclasses import asdict
from itertools import groupby
import json

from .inventory import all_loads, bookings_in, current_boot, device_for
from .model import Cell, Claim, DomainError, Load, Performance, PlanState, Span, ensure_identifier
from .storage import audit, required
from .timeline import capacity_grid
from .wire import canonical, digest


MAX_PLAN_LENGTH = 48
MAX_BOOKINGS = 24


def active_runs(values: list[int]) -> list[Span]:
    out = []
    for active, items in groupby(enumerate(values), key=lambda entry: entry[1] > 0):
        ticks = [i for i, _ in items]
        if active:
            out.append(Span(ticks[0], ticks[-1] + 1))
    return out


def load_errors(load: Load, values: list[int], previous: int = 0, next_value: int = 0) -> list[dict]:
    errors = []
    levels = [previous, *values, next_value]
    for index, (p, q) in enumerate(zip(levels, levels[1:])):
        if abs(p - q) > load.ramp_mw:
            errors.append({'reason': 'ramp', 'index': index, 'values': [p, q]})
    runs = active_runs(values)
    for run in runs:
        if run.length > load.run_ticks:
            errors.append({'reason': 'run-limit', 'span': run.as_list()})
    for before, after in zip(runs, runs[1:]):
        if after.start - before.end < load.rest_ticks:
            errors.append({'reason': 'rest-unavailable', 'span': [before.end,after.start]})
    return errors


def collect_claims(cells: list[Cell]) -> list[Claim]:
    groups = defaultdict(list)
    for cell in cells:
        if cell.power_mw > 0:
            groups[cell.load,cell.booking,cell.power_mw,cell.grade].append(cell.tick)
    out = []
    for (load, booking, mw, grade), ticks in sorted(groups.items()):
        start = end = None
        for t in sorted(ticks):
            if end is None or t != end:
                if end is not None:
                    out.append(Claim(load,booking,Span(start,end),mw,grade))
                start = t
            end = t+1
        out.append(Claim(load,booking,Span(start,end),mw,grade))
    return sorted(out, key=lambda item: (item.window.start,item.load,item.booking))


def budget_deficits(remaining: list[int], window: Span) -> list[dict]:
    return [{'tick': i+window.start, 'reason': 'budget', 'short_mw': -power}
            for i,power in enumerate(remaining) if power < 0]


def support_baselines(window: Span, performance: list[Performance], targets: dict, capacity: list[int]):
    levels = {name: [0] * window.length for name in targets}
    reservation_map = {}
    for item in performance:
        if not window.encloses(item.window):
            raise DomainError('partial-booking-window', f'调度必须容纳 {item.name} 的完整预约')
        for tick in range(item.window.start, item.window.end):
            index = tick-window.start
            levels[item.load][index] = item.minimum_mw
            reservation_map[item.load,index] = item
    remaining = [cap-sum(v[i] for v in levels.values()) for i,cap in enumerate(capacity)]
    failures = budget_deficits(remaining, window)
    for name, values in levels.items():
        failures.extend({'load':name, **problem} for problem in load_errors(targets[name], values))
    return levels, reservation_map, remaining, failures


def extension_limit(load: Load, values: list[int], index: int, ceiling: int, available: int) -> int:
    value = values[index]
    before = values[index-1] if index else 0
    after = values[index+1] if index+1 < len(values) else 0
    return min(ceiling, before + load.ramp_mw, after + load.ramp_mw, value + available)


def award_increment(load: Load, values: list[int], remaining: list[int], index: int, goal: int) -> int:
    if remaining[index] <= 0:
        return 0
    current = values[index]
    maximum = extension_limit(load, values, index, goal, remaining[index])
    if maximum <= current or (current == 0 and maximum < load.floor_mw):
        return 0
    values[index] = maximum
    if current == 0 and load_errors(load, values):
        values[index] = current
        return 0
    add = maximum - current
    remaining[index] -= add
    return add


def award_premiums(window: Span, targets: dict, bookings: list[Performance], levels: dict, remaining: list[int]):
    order = sorted(bookings, key=lambda x: (-x.priority, x.window.end, x.name))
    # At most a finite number of distinct ramp steps per eligible load over the horizon.
    for request in order:
        lo = request.window.start - window.start
        hi = request.window.end - window.start
        current = levels[request.load]
        target = targets[request.load]
        for _ in range(2 * (hi-lo)+1):
            moved = 0
            for index in range(lo,hi):
                moved += award_increment(target,current,remaining,index,request.goal_mw)
            if moved == 0:
                break


def award_cells(window: Span, levels: dict, allocations: dict) -> list[Cell]:
    result = []
    for (load, index), booking in sorted(allocations.items()):
        level = levels[load][index]
        grade = 'goal' if level >= booking.goal_mw else 'minimum' if level >= booking.minimum_mw else 'unfilled'
        result.append(Cell(window.start+index,load,booking.name,level,grade))
    return result


def summaries(bookings: list[Performance], cells: list[Cell], failures: list) -> list[dict]:
    by_booking = defaultdict(list)
    for cell in cells:
        by_booking[cell.booking].append(cell)
    result = []
    for item in bookings:
        points = by_booking[item.name]
        met_floor = sum(point.power_mw >= item.minimum_mw for point in points)
        met_goal = sum(point.power_mw >= item.goal_mw for point in points)
        result.append({'name':item.name, 'window':item.window.as_list(), 'floor_ticks':met_floor if not failures else 0,
                       'goal_ticks':met_goal if not failures else 0, 'energy_mj':sum(p.power_mw for p in points),
                       'uncommitted':bool(failures)})
    return result


def planning_context(db, window: Span) -> dict:
    all_registered = all_loads(db)
    pending = bookings_in(db,window)
    targets = {item.load: all_registered[item.load] for item in pending}
    forecast = capacity_grid(db,window)
    endpoints = {}
    for name, spec in targets.items():
        device = device_for(db, spec.device)
        boot = current_boot(db, device.name)
        endpoints[name] = {'device': device.name, 'mount': device.mount,
                           'boot': boot['generation'] if boot is not None else None}
    return {'loads': targets, 'bookings': pending, 'forecast': forecast, 'endpoints': endpoints}


def context_hash(context: dict) -> str:
    return digest({**context, 'loads': {k:asdict(v) for k,v in context['loads'].items()},
                   'bookings': [asdict(value) for value in context['bookings']]})


def make_schedule(db, window: Span) -> tuple[dict, str]:
    ctx = planning_context(db,window)
    if not ctx['bookings']:
        raise DomainError('empty-window', '这个窗口没有登记演示', status=422)
    if len(ctx['bookings']) > MAX_BOOKINGS:
        raise DomainError('plan-too-large', '这个窗口预约超出单次业务上限', status=422)
    levels, occupancy, remaining, failures = support_baselines(window,ctx['bookings'],ctx['loads'],
        [v['mw'] for v in ctx['forecast'].values()])
    for load, endpoint in ctx['endpoints'].items():
        if endpoint['boot'] is None:
            failures.append({'load':load,'reason':'unknown-device-boot'})
    if not failures:
        award_premiums(window,ctx['loads'],ctx['bookings'],levels,remaining)
    used = award_cells(window,levels,occupancy)
    return {'window':window.as_list(), 'feasible':not failures, 'failures':failures, 'endpoints':ctx['endpoints'],
            'bookings':summaries(ctx['bookings'],used,failures), 'forecast':ctx['forecast'],
            'remaining_mw':remaining, 'claims':[asdict(c) for c in collect_claims(used)] if not failures else []}, context_hash(ctx)


def draft(db, name: str, window: Span, now: int) -> dict:
    ensure_identifier(name,'方案')
    existing = db.execute('SELECT * FROM plans WHERE name=?',(name,)).fetchone()
    if existing is not None:
        if (existing['start'],existing['end']) != (window.start,window.end):
            raise DomainError('plan-conflict', '同名方案已固定其他窗口')
        return plan_view(existing)
    if window.length > MAX_PLAN_LENGTH or window.start <= now:
        raise DomainError('bad-plan-window','方案窗口已开始或超过时长限制',status=422)
    body, snapshot = make_schedule(db,window)
    db.execute('INSERT INTO plans(name,start,end,built_at,snapshot,body,state) VALUES(?,?,?,?,?,?,?)',
               (name,window.start,window.end,now,snapshot,canonical(body),PlanState.DRAFT))
    audit(db,'plan.draft',name,now,{'snapshot':snapshot,'feasible':body['feasible']})
    return plan_view(plan_row(db,name))


def plan_row(db,name: str):
    return required(db,'SELECT * FROM plans WHERE name=?',(name,),'方案')


def plan_view(row) -> dict:
    return {'name':row['name'],'state':row['state'],'made_at':row['built_at'],'input_sha256':row['snapshot'],
            'released_at':row['released_at'],'closed_at':row['close_at'],**json.loads(row['body'])}
