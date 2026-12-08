
from .dispatch import receive_apply
from .inventory import device_for
from .model import DomainError
from .storage import bounded_page, move_clock
from .telemetry import export_event, ingest
from .wire import digest, from_b64


def intake(db, frames):
    accepted = []
    for index, frame in enumerate(frames):
        try:
            move_clock(db, frame.at)
            result = ingest(db, frame.device, from_b64(frame.raw), frame.at, receive_apply)
        except DomainError as exc:
            raise DomainError(exc.code, f'原件索引 {index}：{exc}', status=exc.status) from exc
        accepted.append(result)
    return {'events': accepted, 'created': sum(not item['duplicate'] for item in accepted)}


def archive_device(db, name, after, limit):
    bounded_page(limit)
    device_for(db, name)
    rows = db.execute('SELECT id FROM events WHERE device=? AND id>? ORDER BY id LIMIT ?',
                      (name, after, limit+1)).fetchall()
    entries = [export_event(db, row['id']) for row in rows[:limit]]
    return {'device': name, 'next': entries[-1]['id'] if len(rows) > limit else None,
            'sha256': digest(entries), 'frames': entries}
