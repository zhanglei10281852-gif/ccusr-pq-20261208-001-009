from contextlib import contextmanager
from pathlib import Path
import sqlite3

from .model import DomainError
from .wire import canonical


SCHEMA = '''
CREATE TABLE IF NOT EXISTS installations (
    name TEXT PRIMARY KEY, serial TEXT NOT NULL UNIQUE, address INTEGER NOT NULL,
    protocol INTEGER NOT NULL, role TEXT NOT NULL, config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS loads (
    name TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES installations(name),
    port INTEGER NOT NULL, config TEXT NOT NULL, UNIQUE(device, port)
);
CREATE TABLE IF NOT EXISTS installation_clock (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1), tick INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meter_bindings (
    load TEXT NOT NULL REFERENCES loads(name), device TEXT NOT NULL REFERENCES installations(name),
    port INTEGER NOT NULL, attached_at INTEGER NOT NULL,
    PRIMARY KEY(load,device,port), UNIQUE(device,port)
);
CREATE TABLE IF NOT EXISTS boots (
    device TEXT NOT NULL REFERENCES installations(name), generation INTEGER NOT NULL,
    open_tick INTEGER NOT NULL, close_tick INTEGER, local_anchor INTEGER NOT NULL,
    common_lo INTEGER NOT NULL, common_hi INTEGER NOT NULL, ppm INTEGER NOT NULL,
    first_seq INTEGER NOT NULL, high_seq INTEGER, high_local INTEGER,
    PRIMARY KEY(device, generation)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_boot ON boots(device) WHERE close_tick IS NULL;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, device TEXT NOT NULL, generation INTEGER NOT NULL,
    native_seq INTEGER NOT NULL, seq INTEGER NOT NULL, local INTEGER NOT NULL,
    time_lo INTEGER NOT NULL, time_hi INTEGER NOT NULL, received INTEGER NOT NULL,
    kind TEXT NOT NULL, payload TEXT NOT NULL, content_hash TEXT NOT NULL, raw BLOB NOT NULL,
    outcome TEXT NOT NULL, UNIQUE(device, generation, seq),
    FOREIGN KEY(device,generation) REFERENCES boots(device,generation)
);
CREATE INDEX IF NOT EXISTS event_time ON events(kind,time_lo,time_hi);
CREATE INDEX IF NOT EXISTS event_device ON events(device,generation,kind,local);
CREATE TABLE IF NOT EXISTS budgets (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
    lower_mw INTEGER NOT NULL, upper_mw INTEGER NOT NULL, UNIQUE(name,start,end)
);
CREATE TABLE IF NOT EXISTS bookings (
    name TEXT PRIMARY KEY, load TEXT NOT NULL REFERENCES loads(name),
    start INTEGER NOT NULL, end INTEGER NOT NULL, goal_mw INTEGER NOT NULL,
    min_mw INTEGER NOT NULL, priority INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS plans (
    name TEXT PRIMARY KEY, start INTEGER NOT NULL, end INTEGER NOT NULL,
    built_at INTEGER NOT NULL, snapshot TEXT NOT NULL, body TEXT NOT NULL,
    state TEXT NOT NULL, released_at INTEGER, close_at INTEGER
);
CREATE TABLE IF NOT EXISTS commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT, plan TEXT NOT NULL REFERENCES plans(name),
    load TEXT NOT NULL REFERENCES loads(name), device TEXT NOT NULL REFERENCES installations(name),
    generation INTEGER NOT NULL, mount INTEGER NOT NULL, booking TEXT NOT NULL,
    start INTEGER NOT NULL, end INTEGER NOT NULL, mw INTEGER NOT NULL, grade TEXT NOT NULL,
    state TEXT NOT NULL, offer_at INTEGER, applied_event INTEGER REFERENCES events(id),
    final_reason TEXT, UNIQUE(plan,load,start)
);
CREATE INDEX IF NOT EXISTS command_queue ON commands(device,state,start,end);
CREATE TABLE IF NOT EXISTS handoffs (
    name TEXT PRIMARY KEY, destination TEXT NOT NULL, booking TEXT NOT NULL REFERENCES bookings(name),
    start INTEGER NOT NULL, end INTEGER NOT NULL, issue_at INTEGER NOT NULL,
    content TEXT NOT NULL, content_hash TEXT NOT NULL,
    receipt_at INTEGER, receipt_hash TEXT, UNIQUE(destination,booking,start,end)
);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY, op TEXT NOT NULL, entity TEXT NOT NULL, at INTEGER NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS journal_lookup ON journal(entity,id);
'''


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=4)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA busy_timeout=4000')
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self, *, write: bool = False):
        try:
            with self.connection() as db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                try:
                    yield db
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        except sqlite3.OperationalError as exc:
            if 'locked' in str(exc).lower() or 'busy' in str(exc).lower():
                raise DomainError('storage-busy', '展台暂时正在确认另一份现场来件', status=503) from exc
            raise

    def integrity(self) -> dict:
        with self.connection() as db:
            integrity = db.execute('PRAGMA integrity_check').fetchall()
            broken = db.execute('PRAGMA foreign_key_check').fetchall()
        return {'integrity': [r[0] for r in integrity], 'broken_references': [list(r) for r in broken]}


def required(db: sqlite3.Connection, sql: str, params: tuple, kind: str) -> sqlite3.Row:
    row = db.execute(sql, params).fetchone()
    if row is None:
        raise DomainError('not-found', f'{kind}未登记', status=404)
    return row


def audit(db: sqlite3.Connection, op: str, entity: str, at: int, details: dict) -> int:
    cursor = db.execute('INSERT INTO journal(op,entity,at,data) VALUES(?,?,?,?)',
                        (op, entity, at, canonical(details)))
    return int(cursor.lastrowid)


def bounded_page(value: int) -> int:
    if not 1 <= value <= 100:
        raise DomainError('invalid-limit', '查询页长须在 1–100', status=422)
    return value


def safe_insert(db: sqlite3.Connection, table: str, name: str, values: dict) -> bool:
    if table not in {'installations', 'loads', 'bookings'}:
        raise ValueError('immutable named record table required')
    existing = db.execute(f'SELECT * FROM {table} WHERE name=?', (name,)).fetchone()
    if existing is not None:
        if all(existing[key] == value for key, value in values.items()):
            return False
        raise DomainError('name-conflict', f'{name} 已采用不同的内容')
    fields = ['name', *values]
    marks = ','.join('?' for _ in fields)
    try:
        db.execute(f'INSERT INTO {table}({",".join(fields)}) VALUES({marks})', (name, *values.values()))
    except sqlite3.IntegrityError as exc:
        raise DomainError('identity-conflict', '该物理设备或通道已被另一名称使用') from exc
    return True


def counts(db: sqlite3.Connection) -> dict:
    tables = ('installations', 'loads', 'boots', 'events', 'bookings', 'plans', 'commands', 'handoffs')
    return {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in tables}


def log_page(db: sqlite3.Connection, after: int, limit: int, entity: str | None) -> list:
    bounded_page(limit)
    if entity is None:
        sql = 'SELECT * FROM journal WHERE id>? ORDER BY id LIMIT ?'
        args = (after, limit)
    else:
        sql = 'SELECT * FROM journal WHERE entity=? AND id>? ORDER BY id LIMIT ?'
        args = (entity, after, limit)
    return db.execute(sql, args).fetchall()


def read_clock(db) -> int:
    clock = db.execute('SELECT tick FROM installation_clock WHERE singleton=1').fetchone()
    return clock[0] if clock else 0


def move_clock(db, tick: int):
    if not 0 <= tick <= 2**40:
        raise DomainError('invalid-clock', '展台共同时刻超限', status=422)
    if tick < read_clock(db):
        raise DomainError('clock-backwards', '接收时刻不能倒退；请保留报文中的原始设备时刻')
    db.execute('INSERT INTO installation_clock(singleton,tick) VALUES(1,?) '
               'ON CONFLICT(singleton) DO UPDATE SET tick=excluded.tick', (tick,))
