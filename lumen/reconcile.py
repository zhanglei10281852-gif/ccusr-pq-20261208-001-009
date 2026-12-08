
from .inventory import booking_for, load_for
from .model import Span
from .reporting import report
from .timeline import merge_adjacent


def partitions(entry):
    window = entry['window']
    adoption = entry['adoption']['confirmed']
    measurements = entry['measurement']['points']
    marks = {window[0], window[1]}
    for record in adoption + measurements:
        marks.update(record['span'])
    edges = sorted(marks)
    for first, last in zip(edges, edges[1:]):
        command = next((row for row in adoption if row['span'][0] <= first < row['span'][1]), None)
        reading = next((row for row in measurements if row['span'][0] <= first < row['span'][1]), None)
        yield Span(first, last), command, reading


def compare(command, sample):
    if command is None:
        if sample is None:
            return 'unobserved'
        if sample['power_mw'][0] > 0:
            return 'measured-without-proof'
        return 'no-confirmed-adoption'
    if sample is None:
        return 'proof-without-meter'
    low, high = sample['power_mw']
    if high < command['mw']:
        return 'below-adopted'
    if low > command['mw']:
        return 'above-adopted'
    return 'coincident'


def differences(entry):
    output = []
    for span, command, sample in partitions(entry):
        entry_line = {
            'window': span.as_list(),
            'state': compare(command, sample),
            'command': command['command'] if command else None,
            'intended_mw': command['mw'] if command else None,
            'range_mw': sample['power_mw'] if sample else None,
            'meter_events': sample['events'] if sample else [],
        }
        output.append(entry_line)
    return output


def run_review(db, name, known_at, window):
    entry = report(db, name, known_at, window)
    detail = differences(entry)
    by_category = {}
    for row in detail:
        by_category.setdefault(row['state'], []).append(Span(*row['window']))
    booking = booking_for(db, name)
    target = load_for(db, booking.load)
    categories = {}
    for state, spans in sorted(by_category.items()):
        categories[state] = {'ticks': sum(span.length for span in spans), 'ranges': merge_adjacent(spans)}
    return {'booking': name, 'load': target.name, 'known_at': known_at, 'window': entry['window'],
            'categories': categories, 'timeline': detail}


def operator_queue(db, window, clock):
    rows = db.execute(
        'SELECT b.*,l.device,l.port FROM bookings b JOIN loads l ON l.name=b.load '
        'WHERE b.start<? AND b.end>? ORDER BY b.start,b.priority DESC,b.name',
        (window.end, window.start),
    ).fetchall()
    agenda = []
    for request in rows:
        scoped = window.intersection(Span(request['start'], request['end']))
        live = report(db, request['name'], clock, scoped)
        commands = db.execute(
            'SELECT c.id,c.state,c.start,c.end,c.final_reason FROM commands c '
            'WHERE booking=? AND start<? AND end>? ORDER BY start,id',
            (request['name'], scoped.end, scoped.start),
        ).fetchall()
        agenda.append({
            'booking': request['name'],
            'device': request['device'],
            'port': request['port'],
            'window': scoped.as_list(),
            'priority': request['priority'],
            'progress': classify_progress(live, commands, clock),
            'commands': [dict(command) for command in commands],
            'metered_ticks': live['measurement']['covered_ticks'],
            'known_adoption_ticks': live['adoption']['confirmed_ticks'],
        })
    return {'window': window.as_list(), 'at': clock, 'bookings': agenda}


def classify_progress(entry, commands, clock):
    if entry['settlement_ready']:
        return 'ready-for-handoff'
    if entry['ended']:
        return 'evidence-needed'
    if entry['window'][0] > clock:
        return 'scheduled' if commands else 'awaiting-plan'
    if entry['adoption']['confirmed']:
        return 'adopted'
    if any(row['state'] == 'offered' and row['end'] > clock for row in commands):
        return 'awaiting-physical-proof'
    if any(row['state'] == 'queued' and row['end'] > clock for row in commands):
        return 'awaiting-live-gate'
    return 'awaiting-plan'
