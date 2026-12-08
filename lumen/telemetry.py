from collections.abc import Callable
from dataclasses import dataclass
import json
import sqlite3

from .inventory import Device, boot_from, current_boot, device_for, known_boot
from .model import Bound, DomainError, Event, Kind, Span
from .storage import audit, bounded_page, required
from .wire import canonical, decode, extend_counter, packed


REORDER_WINDOW = 2048
MAX_FUTURE_CLOCK = 2
MAX_SESSION_DISTANCE = 12 * 60 * 60
KIND_ROLE = {
    Kind.SUPPLY: {'supply-meter'},
    Kind.DRAW: {'controller', 'draw-meter'},
    Kind.CONTACT: {'controller'},
    Kind.APPLIED: {'controller'},
    Kind.HELLO: {'supply-meter', 'controller', 'draw-meter'},
}


@dataclass(frozen=True)
class Observation:
    event_id: int
    device: str
    port: int
    generation: int
    local: int
    time: Bound
    data: dict

    @property
    def reading(self) -> Bound:
        value = self.data['mw']
        tolerance = self.data['error_mw']
        return Bound(max(0, value - tolerance), value + tolerance)

    @property
    def usable(self) -> bool:
        flags = self.data['flags']
        return bool(flags & 1) and not bool(flags & 6)


def observe(row: sqlite3.Row) -> Observation:
    data = json.loads(row['payload'])
    return Observation(row['id'], row['device'], data['port'], row['generation'], row['local'],
                       Bound(row['time_lo'], row['time_hi']), data)


def validate_role(spec: Device, event: Event):
    if spec.role not in KIND_ROLE[event.kind]:
        raise DomainError('wrong-event-role', '报文用途和该实物职责不符', status=422)
    if event.kind == Kind.HELLO:
        if event.data['revision'] != spec.protocol:
            raise DomainError('wrong-hello-revision', '芯片报告的代次与已登记协议不符', status=422)
        return
    if event.data['port'] not in spec.ports:
        raise DomainError('wrong-event-port', '现场报文不属于设备的通道', status=422)
    if event.data['mount'] != spec.mount:
        raise DomainError('wrong-installation', '报文来自未采用的装配', status=422)


def resolve_position(boot: sqlite3.Row, event: Event, spec: Device) -> tuple[int, int]:
    latest_seq = boot['high_seq'] if boot['high_seq'] is not None else boot['first_seq']
    seq = extend_counter(event.sequence, latest_seq, 16)
    if seq < boot['first_seq'] or abs(seq - latest_seq) > REORDER_WINDOW:
        raise DomainError('outside-sequence-window', '帧序已经超出当前启动可对齐范围')
    if spec.protocol == 1:
        reference = boot['high_local'] if boot['high_local'] is not None else boot['local_anchor']
        tick = extend_counter(event.tick, reference, 16)
    else:
        tick = event.tick
    if abs(tick - boot['local_anchor']) > MAX_SESSION_DISTANCE:
        raise DomainError('clock-limit', '已超出本次可信时钟锚距离')
    return seq, tick


def check_order(db, event: Event, seq: int, local: int):
    # The native sequence is the write order, not the network delivery order.
    before = db.execute('SELECT local FROM events WHERE device=? AND generation=? AND seq<? ORDER BY seq DESC LIMIT 1',
                        (event.device, event.boot, seq)).fetchone()
    after = db.execute('SELECT local FROM events WHERE device=? AND generation=? AND seq>? ORDER BY seq LIMIT 1',
                       (event.device, event.boot, seq)).fetchone()
    if (before and before['local'] > local) or (after and after['local'] < local):
        raise DomainError('clock-order-conflict', '该帧会让同代本地时间倒流')


def classify(boot: sqlite3.Row, at: Bound, received: int) -> str:
    if at.lo > received + MAX_FUTURE_CLOCK:
        raise DomainError('future-event', '实采时间远晚于收件时间')
    if at.hi < boot['open_tick']:
        raise DomainError('preboot-event', '报文时刻早于该装配启动')
    if boot['close_tick'] is not None:
        return 'historical' if at.hi < boot['close_tick'] else 'outside-boot'
    if at.lo < boot['open_tick']:
        return 'ambiguous-opening'
    return 'current'


def summary(row: sqlite3.Row, duplicate=False) -> dict:
    return {'id': row['id'], 'device': row['device'], 'boot': row['generation'], 'seq': row['seq'],
            'native_seq': row['native_seq'], 'local': row['local'], 'time': [row['time_lo'], row['time_hi']],
            'kind': row['kind'], 'outcome': row['outcome'], 'duplicate': duplicate,
            'sha256': row['content_hash'], 'payload': json.loads(row['payload'])}


def ingest(db, device: str, raw: bytes, received: int, applied: Callable | None = None) -> dict:
    spec = device_for(db, device)
    event = decode(raw, spec.name, spec.address, (spec.protocol,))
    validate_role(spec, event)
    boot = known_boot(db, spec.name, event.boot)
    seq, tick = resolve_position(boot, event, spec)
    found = db.execute('SELECT * FROM events WHERE device=? AND generation=? AND seq=?',
                       (event.device, event.boot, seq)).fetchone()
    if found is not None:
        if found['content_hash'] != event.wire:
            raise DomainError('sequence-conflict', '同一实采槽已有另一份原件')
        return summary(found, duplicate=True)
    at = boot_from(boot).map(tick)
    outcome = classify(boot, at, received)
    check_order(db, event, seq, tick)
    cursor = db.execute('INSERT INTO events(device,generation,native_seq,seq,local,time_lo,time_hi,received,'
                        'kind,payload,content_hash,raw,outcome) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (event.device, event.boot, event.sequence, seq, tick, at.lo, at.hi, received,
                         event.kind.value, canonical(event.data), event.wire, raw, outcome))
    event_id = cursor.lastrowid
    if boot['high_seq'] is None or seq > boot['high_seq']:
        db.execute('UPDATE boots SET high_seq=?, high_local=? WHERE device=? AND generation=?',
                   (seq, tick, event.device, event.boot))
    row = event_row(db, event_id)
    if event.kind == Kind.APPLIED and applied is not None:
        detail = applied(db, row)
        if detail != outcome:
            db.execute('UPDATE events SET outcome=? WHERE id=?', (detail, event_id))
            row = event_row(db, event_id)
    audit(db, 'frame.accept', device, received, {'event': event_id, 'kind': event.kind.value, 'outcome': row['outcome']})
    return summary(row)


def event_row(db, event_id: int):
    return required(db, 'SELECT * FROM events WHERE id=?', (event_id,), '原始报文')


def export_event(db, event_id: int) -> dict:
    row = event_row(db, event_id)
    return {**summary(row), 'received': row['received'], 'raw': packed(row['raw'])}


def history(db, device: str, after: int, limit: int) -> list[dict]:
    bounded_page(limit)
    device_for(db, device)
    keys = (device, after, limit)
    return [summary(row) for row in db.execute('SELECT * FROM events WHERE device=? AND id>? ORDER BY id LIMIT ?', keys)]


def measured(db, device: str, kind: Kind, window: Span, known_at: int, port: int,
             max_hold: int) -> list[Observation]:
    candidates = db.execute('SELECT * FROM events WHERE device=? AND kind=? '
                            'AND time_lo<? AND time_hi>=? AND received<=? '
                            'AND outcome IN (\'current\',\'historical\') ORDER BY time_lo,local,id',
                            (device, kind.value, window.end, max(0,window.start-max_hold), known_at))
    out = [observe(row) for row in candidates]
    return [value for value in out if value.port == port]


def latest_current(db, device: str, kind: Kind, tick: int, port: int | None = None) -> Observation | None:
    boot = current_boot(db, device)
    if not boot:
        return None
    sql = ('SELECT * FROM events WHERE device=? AND generation=? AND kind=? AND time_hi<=? '
           'AND received<=? AND outcome=\'current\' ORDER BY local DESC, seq DESC, id DESC')
    for row in db.execute(sql, (device, boot['generation'], kind.value, tick, tick)):
        if port is None or json.loads(row['payload']).get('port') == port:
            return observe(row)
    return None


def usable_contact(db, device: Device, port: int, now: int) -> Observation | None:
    value = latest_current(db, device.name, Kind.CONTACT, now, port)
    if not value or not value.data['latched'] or now - value.time.lo > device.stale_limit:
        return None
    return value
