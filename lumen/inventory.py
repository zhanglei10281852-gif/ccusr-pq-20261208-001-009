from dataclasses import asdict, dataclass
import json
import sqlite3

from .model import Anchor, Bound, Budget, DomainError, Load, LoadStyle, Performance, Span, ensure_identifier
from .storage import audit, required, safe_insert
from .wire import canonical


ROLES = {'supply-meter', 'controller', 'draw-meter'}


@dataclass(frozen=True)
class Device:
    name: str
    serial: str
    address: int
    protocol: int
    role: str
    mount: int
    ports: tuple[int, ...]
    sample_hold: int
    stale_limit: int

    def validate(self):
        ensure_identifier(self.name, '设备')
        ensure_identifier(self.serial, '实物')
        if self.role not in ROLES or self.protocol not in (1, 2):
            raise DomainError('bad-device', '设备类别或固件协议代未支持', status=422)
        if not 1 <= self.address <= 65535 or not 1 <= self.mount <= 65535:
            raise DomainError('bad-device', '地址、装配号须可由协议读回', status=422)
        if not self.ports or len(set(self.ports)) != len(self.ports):
            raise DomainError('bad-ports', '设备需要独立现场通道', status=422)
        if any(not 0 <= port <= 31 for port in self.ports):
            raise DomainError('bad-ports', '当前现场通道超出设备载荷范围', status=422)
        if not 1 <= self.sample_hold <= 30 or not self.sample_hold <= self.stale_limit <= 300:
            raise DomainError('bad-device-clock', '样本保持和断联界不正确', status=422)
        if self.role == 'supply-meter' and len(self.ports) != 1:
            raise DomainError('bad-ports', '电源表每台声明一个独立计量通道', status=422)

    @property
    def tick_width(self) -> int:
        return 16 if self.protocol == 1 else 32


def device_from(row: sqlite3.Row) -> Device:
    data = json.loads(row['config'])
    return Device(row['name'], row['serial'], row['address'], row['protocol'], row['role'], data['mount'],
                  tuple(data['ports']), data['sample_hold'], data['stale_limit'])


def device_for(db, name: str) -> Device:
    return device_from(required(db, 'SELECT * FROM installations WHERE name=?', (name,), '设备'))


def register_device(db, spec: Device, now: int) -> dict:
    spec.validate()
    config = {key: getattr(spec, key) for key in ('mount', 'ports', 'sample_hold', 'stale_limit')}
    added = safe_insert(db, 'installations', spec.name, {
        'serial': spec.serial, 'address': spec.address, 'protocol': spec.protocol,
        'role': spec.role, 'config': canonical(config),
    })
    if added:
        audit(db, 'device.register', spec.name, now, asdict(spec))
    return {**asdict(spec), 'created': added}


def load_from(row: sqlite3.Row) -> Load:
    data = json.loads(row['config'])
    return Load(row['name'], row['device'], row['port'], LoadStyle(data.pop('style')), **data)


def load_for(db, name: str) -> Load:
    return load_from(required(db, 'SELECT * FROM loads WHERE name=?', (name,), '展台负载'))


def all_loads(db) -> dict[str, Load]:
    return {row['name']: load_from(row) for row in db.execute('SELECT * FROM loads ORDER BY name')}


def register_load(db, spec: Load, now: int) -> dict:
    ensure_identifier(spec.name, '负载')
    controller = device_for(db, spec.device)
    if controller.role != 'controller' or spec.port not in controller.ports:
        raise DomainError('unknown-port', '负载必须对应已登记的控制器通道', status=422)
    spec.validate()
    changes = asdict(spec)
    for key in ('name', 'device', 'port'):
        del changes[key]
    made = safe_insert(db, 'loads', spec.name, {
        'device': spec.device, 'port': spec.port, 'config': canonical(changes),
    })
    if made:
        audit(db, 'load.register', spec.name, now, asdict(spec))
    return {**asdict(spec), 'created': made}


def boot_from(row: sqlite3.Row) -> Anchor:
    return Anchor(row['generation'], row['local_anchor'], Bound(row['common_lo'], row['common_hi']), row['ppm'])


def current_boot(db, name: str) -> sqlite3.Row | None:
    return db.execute('SELECT * FROM boots WHERE device=? AND close_tick IS NULL', (name,)).fetchone()


def known_boot(db, name: str, generation: int) -> sqlite3.Row:
    return required(db, 'SELECT * FROM boots WHERE device=? AND generation=?', (name, generation), '设备启动')


def establish_boot(db, name: str, anchor: Anchor, first_seq: int, now: int) -> dict:
    spec = device_for(db, name)
    if anchor.index >= 65536 or not 0 <= first_seq <= 65535:
        raise DomainError('bad-boot', '启动号或起始帧序超出实际位宽', status=422)
    if not anchor.common.lo <= now <= anchor.common.hi:
        raise DomainError('unwitnessed-anchor', '须在共同时钟锚区间内确认本地板卡', status=422)
    previous = current_boot(db, name)
    same = db.execute('SELECT * FROM boots WHERE device=? AND generation=?', (name, anchor.index)).fetchone()
    if same:
        if boot_from(same) != anchor or same['first_seq'] != first_seq:
            raise DomainError('boot-conflict', '既有启动身份的锚不能被替换')
        if same['close_tick'] is not None:
            raise DomainError('old-boot', '已结束的启动代不能再次启用')
        return {'device': name, 'boot': anchor.index, 'active': True, 'created': False}
    if previous is not None:
        if now <= previous['open_tick']:
            raise DomainError('stale-boot-clock', '复位确认不晚于上次启动')
        db.execute('UPDATE boots SET close_tick=? WHERE device=? AND generation=?',
                   (now, name, previous['generation']))
    db.execute('INSERT INTO boots(device,generation,open_tick,local_anchor,common_lo,common_hi,ppm,first_seq) '
               'VALUES(?,?,?,?,?,?,?,?)', (name, anchor.index, now, anchor.local, anchor.common.lo,
                                           anchor.common.hi, anchor.error_ppm, first_seq))
    audit(db, 'boot.seen', name, now, {'serial': spec.serial, 'generation': anchor.index,
                                      'prior': previous['generation'] if previous else None})
    return {'device': name, 'boot': anchor.index, 'active': True, 'created': True}


def add_budget(db, budget: Budget, now: int) -> dict:
    ensure_identifier(budget.source, '供能预报')
    if not 0 <= budget.dependable_mw <= budget.maximum_mw <= 60_000:
        raise DomainError('bad-budget', '预报功率界不合法', status=422)
    if budget.window.length > 120:
        raise DomainError('bad-budget', '单份调度预报超过 120 刻度', status=422)
    found = db.execute('SELECT * FROM budgets WHERE name=? AND start=? AND end=?',
                       (budget.source, budget.window.start, budget.window.end)).fetchone()
    if found and (found['lower_mw'], found['upper_mw']) != (budget.dependable_mw, budget.maximum_mw):
        raise DomainError('forecast-conflict', '同一预报原件已受理不同功率')
    if not found:
        db.execute('INSERT INTO budgets(name,start,end,lower_mw,upper_mw) VALUES(?,?,?,?,?)',
                   (budget.source, budget.window.start, budget.window.end,
                    budget.dependable_mw, budget.maximum_mw))
        audit(db, 'forecast.add', budget.source, now, asdict(budget))
    return {**asdict(budget), 'created': not bool(found)}


def performance_from(row: sqlite3.Row) -> Performance:
    return Performance(row['name'], row['load'], Span(row['start'], row['end']), row['goal_mw'],
                       row['min_mw'], row['priority'])


def booking_for(db, name: str) -> Performance:
    return performance_from(required(db, 'SELECT * FROM bookings WHERE name=?', (name,), '预约'))


def bookings_in(db, window: Span) -> list[Performance]:
    sql = 'SELECT * FROM bookings WHERE start<? AND end>? ORDER BY priority DESC,name'
    return [performance_from(r) for r in db.execute(sql, (window.end, window.start))]


def submit_booking(db, request: Performance, now: int) -> dict:
    ensure_identifier(request.name, '预约')
    spec = load_for(db, request.load)
    request.validate(spec)
    existing = db.execute('SELECT * FROM bookings WHERE name=?', (request.name,)).fetchone()
    if not existing and request.window.start <= now:
        raise DomainError('past-booking', '新预约必须在窗口前提交')
    crossing = db.execute('SELECT * FROM bookings WHERE name<>? AND load=? AND start<? AND end>?',
                          (request.name, request.load, request.window.end, request.window.start)).fetchone()
    if crossing:
        raise DomainError('booking-overlap', f'同一负载不能同时承诺给 {crossing["name"]}')
    made = safe_insert(db, 'bookings', request.name, {'load': request.load, 'start': request.window.start,
        'end': request.window.end, 'goal_mw': request.goal_mw, 'min_mw': request.minimum_mw,
        'priority': request.priority})
    if made:
        audit(db, 'booking.add', request.name, now, asdict(request))
    return {**asdict(request), 'created': made}


def bind_meter(db, load: str, device: str, port: int, now: int) -> dict:
    load_for(db, load)
    meter = device_for(db, device)
    if meter.role != 'draw-meter' or port not in meter.ports:
        raise DomainError('meter-port', '见证端必须是已登记的独立计量通道', status=422)
    row = db.execute('SELECT * FROM meter_bindings WHERE device=? AND port=?', (device, port)).fetchone()
    if row is not None and row['load'] != load:
        raise DomainError('meter-in-use', '计量端已用于另一负载')
    if row is None:
        db.execute('INSERT INTO meter_bindings(load,device,port,attached_at) VALUES(?,?,?,?)',
                   (load, device, port, now))
        audit(db, 'meter.bind', load, now, {'device': device, 'port': port})
    return {'load': load, 'device': device, 'port': port,
            'attached_at': now if row is None else row['attached_at'], 'created': row is None}
