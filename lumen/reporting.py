
from collections import defaultdict
from dataclasses import asdict
import hmac
import json

from .inventory import booking_for, load_for
from .model import DomainError, Span, ensure_identifier
from .storage import audit, bounded_page, required
from .telemetry import export_event
from .timeline import measured_draw, merge_adjacent, spans_except
from .wire import canonical, digest


def proof_rows(db, name, scope, known_at):
    return db.execute(
        'SELECT c.id,c.start,c.end,c.mw,c.plan,c.offer_at,c.applied_event,'
        'e.time_lo,e.time_hi,e.received,e.content_hash,b.close_tick '
        'FROM commands c JOIN plans p ON p.name=c.plan JOIN events e ON c.applied_event=e.id '
        'JOIN boots b ON b.device=c.device AND b.generation=c.generation '
        'WHERE c.booking=? AND c.start<? AND c.end>? AND e.received<=? AND p.released_at<=? '
        'ORDER BY c.start,c.id', (name, scope.end, scope.start, known_at, known_at)
    ).fetchall()


def adoption(db, name, scope, known_at):
    proven = []
    for row in proof_rows(db, name, scope, known_at):
        start = max(scope.start, row['time_hi'])
        end = min(row['end'], known_at+1, scope.end)
        if row['close_tick'] is not None:
            end = min(end, row['close_tick'])
        if start >= end:
            continue
        proven.append({'span': [start, end], 'command': row['id'], 'plan': row['plan'],
                       'mw': row['mw'], 'raw_event': row['applied_event'], 'sha256': row['content_hash']})
    spans = [Span(*item['span']) for item in proven]
    unverified = spans_except(scope, spans)
    proven_ticks = scope.length - sum(part.length for part in unverified)
    return {'confirmed': proven, 'unknown': merge_adjacent(unverified), 'confirmed_ticks': proven_ticks,
            'complete': not unverified}


def scoped(db, booking, window):
    request = booking_for(db, booking)
    scope = window or request.window
    if not request.window.encloses(scope):
        raise DomainError('scope-outside-booking', '交接范围须落在原预约窗口内', status=422)
    return request, scope


def report(db, booking, known_at, window=None):
    request, scope = scoped(db, booking, window)
    load = load_for(db, request.load)
    evidence = adoption(db, booking, scope, known_at)
    draw = measured_draw(db, load, scope, known_at)
    ended = known_at >= scope.end
    return {'booking': asdict(request), 'window': scope.as_list(), 'known_at': known_at,
            'ended': ended, 'adoption': evidence, 'measurement': draw,
            'settlement_ready': ended and draw['complete'] and bool(evidence['confirmed'])}


def evidence_index(db, entry):
    tags = defaultdict(set)
    for proof in entry['adoption']['confirmed']:
        tags[proof['raw_event']].add('adoption')
    for point in entry['measurement']['points']:
        for identifier in point['events']:
            tags[identifier].add('draw')
    sources = []
    for identifier, uses in sorted(tags.items()):
        frame = export_event(db, identifier)
        sources.append({'event': identifier, 'uses': sorted(uses), 'device': frame['device'],
                        'kind': frame['kind'], 'sha256': frame['sha256']})
    return sources


def handoff_row(db, name):
    return required(db, 'SELECT * FROM handoffs WHERE name=?', (name,), '交接单')


def handoff_view(row):
    return {'name': row['name'], 'destination': row['destination'], 'booking': row['booking'],
            'window': [row['start'], row['end']], 'issued_at': row['issue_at'],
            'manifest_sha256': row['content_hash'], 'received_at': row['receipt_at'],
            'state': 'received' if row['receipt_at'] is not None else 'issued'}


def verify_destination(row, destination):
    if row['destination'] != destination:
        raise DomainError('handoff-destination', '交接单未签发给这个收件端', status=403)


def issue(db, name, destination, booking, window, now):
    ensure_identifier(name, '交接单')
    ensure_identifier(destination, '收件端')
    _, scope = scoped(db, booking, window)
    same = db.execute('SELECT * FROM handoffs WHERE name=?', (name,)).fetchone()
    if same is not None:
        if (same['destination'], same['booking'], same['start'], same['end']) != (
            destination, booking, scope.start, scope.end,
        ):
            raise DomainError('handoff-conflict', '同名原件已经签发给其他范围或收件端')
        return handoff_view(same)
    rival = db.execute('SELECT name FROM handoffs WHERE destination=? AND booking=? AND start=? AND end=?',
                       (destination, booking, scope.start, scope.end)).fetchone()
    if rival:
        raise DomainError('scope-already-issued', f'本收件端应继续使用 {rival["name"]}')
    evidence = report(db, booking, now, scope)
    if not evidence['settlement_ready']:
        raise DomainError('settlement-pending', '交件须在范围结束后具备完整实耗覆盖和实际采用证据')
    body = {'version': 1, 'destination': destination, 'report': evidence, 'sources': evidence_index(db, evidence)}
    checksum = digest(body)
    db.execute('INSERT INTO handoffs(name,destination,booking,start,end,issue_at,content,content_hash) '
               'VALUES(?,?,?,?,?,?,?,?)', (name, destination, booking, scope.start, scope.end, now,
                                          canonical(body), checksum))
    audit(db, 'handoff.issue', name, now, {'destination': destination, 'sha256': checksum})
    return handoff_view(handoff_row(db, name))


def read_handoff(db, name, destination):
    row = handoff_row(db, name)
    verify_destination(row, destination)
    return {**handoff_view(row), 'manifest': json.loads(row['content'])}


def acknowledge(db, name, destination, checksum, now):
    row = handoff_row(db, name)
    verify_destination(row, destination)
    if len(checksum) != 64 or any(character not in '0123456789abcdef' for character in checksum):
        raise DomainError('bad-handoff-digest', '交接指纹应为小写 SHA-256', status=422)
    if not hmac.compare_digest(row['content_hash'], checksum):
        raise DomainError('handoff-digest', '收件端提供的原件指纹与签发内容不符')
    if now < row['issue_at']:
        raise DomainError('ack-time', '签收时刻早于签发')
    if row['receipt_at'] is None:
        db.execute('UPDATE handoffs SET receipt_at=?,receipt_hash=? WHERE name=?',
                   (now, checksum, name))
        audit(db, 'handoff.ack', name, now, {'destination': destination, 'sha256': checksum})
    return handoff_view(handoff_row(db, name))


def inbox(db, destination, after, limit):
    ensure_identifier(destination, '收件端')
    bounded_page(limit)
    rows = db.execute('SELECT * FROM handoffs WHERE destination=? AND name>? ORDER BY name LIMIT ?',
                      (destination, after, limit))
    return [handoff_view(row) for row in rows]


def read_source(db, name, destination, identifier):
    row = handoff_row(db, name)
    verify_destination(row, destination)
    snapshot = json.loads(row['content'])
    source = next((entry for entry in snapshot['sources'] if entry['event'] == identifier), None)
    if not source:
        raise DomainError('event-out-of-scope', '该报文没有纳入这份交接单', status=404)
    raw = export_event(db, identifier)
    if not hmac.compare_digest(raw['sha256'], source['sha256']):
        raise DomainError('evidence-corrupt', '已签发的证据指纹与现场归档不一致', status=500)
    return raw
