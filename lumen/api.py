
from contextlib import contextmanager
import json
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from . import dispatch, inventory, planning, reporting, telemetry
from .capture import archive_device, intake
from .model import DomainError, Span
from .reconcile import operator_queue, run_review
from .requests import (
    At, BookingRequest, BootRequest, BudgetRequest, BundleRequest, DeviceRequest, DraftRequest,
    Frame, IssueRequest, LoadRequest, MeterRequest, PollRequest, ReceiptRequest,
)
from .storage import Store, counts, log_page, move_clock, read_clock
from .wire import from_b64


After = Annotated[int, Query(ge=0, le=2**40)]
Limit = Annotated[int, Query(ge=1, le=100)]
Tick = Annotated[int, Query(ge=0, le=2**40)]


def create_app(path: str | Path) -> FastAPI:
    store = Store(path)
    app = FastAPI(title='微光展台边缘台', version='1.0')

    @contextmanager
    def writing(at):
        with store.transaction(write=True) as db:
            move_clock(db, at)
            yield db

    @app.exception_handler(DomainError)
    async def domain_error(_, exc):
        return JSONResponse({'code': exc.code, 'detail': str(exc)}, status_code=exc.status)

    @app.get('/status')
    def status():
        with store.transaction() as db:
            return {'at': read_clock(db), 'records': counts(db), 'store': store.integrity()}

    @app.post('/devices')
    def add_device(req: DeviceRequest):
        with writing(req.at) as db:
            return inventory.register_device(db, req.domain(), req.at)

    @app.get('/devices/{name}')
    def get_device(name: str):
        with store.transaction() as db:
            device = inventory.device_for(db, name)
            boot = inventory.current_boot(db, name)
            bindings = db.execute(
                'SELECT load,port,attached_at FROM meter_bindings WHERE device=? ORDER BY port', (name,)
            ).fetchall()
            fields = ('generation', 'open_tick', 'local_anchor', 'common_lo', 'common_hi', 'high_seq')
            return {'configuration': asdict(device), 'bindings': [dict(row) for row in bindings],
                    'current_boot': {key: boot[key] for key in fields} if boot is not None else None}

    @app.post('/devices/{name}/boots')
    def add_boot(name: str, req: BootRequest):
        with writing(req.at) as db:
            return inventory.establish_boot(db, name, req.domain(), req.first_seq, req.at)

    @app.post('/loads')
    def add_load(req: LoadRequest):
        with writing(req.at) as db:
            return inventory.register_load(db, req.domain(), req.at)

    @app.post('/meters')
    def assign_meter(req: MeterRequest):
        with writing(req.at) as db:
            return inventory.bind_meter(db, req.load, req.device, req.port, req.at)

    @app.post('/forecasts')
    def add_forecast(req: BudgetRequest):
        with writing(req.at) as db:
            return inventory.add_budget(db, req.domain(), req.at)

    @app.post('/bookings')
    def add_booking(req: BookingRequest):
        with writing(req.at) as db:
            return inventory.submit_booking(db, req.domain(), req.at)

    @app.post('/plans')
    def draft(req: DraftRequest):
        with writing(req.at) as db:
            return planning.draft(db, req.name, req.window.domain(), req.at)

    @app.get('/plans/{name}')
    def get_plan(name: str):
        with store.transaction() as db:
            return planning.plan_view(planning.plan_row(db, name))

    @app.post('/plans/{name}/release')
    def release(name: str, req: At):
        with writing(req.at) as db:
            return dispatch.release(db, name, req.at)

    @app.post('/plans/{name}/close')
    def close(name: str, req: At):
        with writing(req.at) as db:
            return dispatch.close(db, name, req.at)

    @app.get('/plans/{name}/commands')
    def commands(name: str, after: After = 0, limit: Limit = 50):
        with store.transaction() as db:
            return dispatch.command_page(db, name, after, limit)

    @app.post('/devices/{name}/poll')
    def poll(name: str, req: PollRequest):
        with writing(req.at) as db:
            return dispatch.poll(db, name, req.boot, req.at)

    @app.post('/devices/{name}/frames')
    def frame(name: str, req: Frame):
        with writing(req.at) as db:
            return telemetry.ingest(db, name, from_b64(req.raw), req.at, dispatch.receive_apply)

    @app.post('/frames/bundle')
    def bundle(req: BundleRequest):
        with store.transaction(write=True) as db:
            return intake(db, req.frames)

    @app.get('/devices/{name}/frames')
    def frames(name: str, after: After = 0, limit: Limit = 50):
        with store.transaction() as db:
            return telemetry.history(db, name, after, limit)

    @app.get('/devices/{name}/capture')
    def capture(name: str, after: After = 0, limit: Limit = 50):
        with store.transaction() as db:
            return archive_device(db, name, after, limit)

    @app.get('/frames/{identifier}')
    def frame_record(identifier: int):
        with store.transaction() as db:
            return telemetry.export_event(db, identifier)

    @app.get('/bookings/{name}/report')
    def report(name: str, known_at: Tick | None = None, start: Tick | None = None, end: Tick | None = None):
        if (start is None) != (end is None):
            raise HTTPException(422, '同时填写开始与结束时刻')
        scope = Span(start, end) if start is not None and end is not None else None
        with store.transaction() as db:
            clock = read_clock(db)
            if known_at is not None and known_at > clock:
                raise DomainError('unknown-clock', '查证时刻晚于现场时钟', status=422)
            return reporting.report(db, name, clock if known_at is None else known_at, scope)

    @app.get('/bookings/{name}/review')
    def review(name: str, known_at: Tick | None = None):
        with store.transaction() as db:
            clock = read_clock(db)
            if known_at is not None and known_at > clock:
                raise DomainError('unknown-clock', '查证时刻晚于现场时钟', status=422)
            return run_review(db, name, clock if known_at is None else known_at, None)

    @app.get('/agenda')
    def agenda(start: Tick, end: Tick):
        window = Span(start, end)
        if window.length > 120:
            raise DomainError('agenda-window', '工作台最多显示 120 刻度', status=422)
        with store.transaction() as db:
            return operator_queue(db, window, read_clock(db))

    @app.post('/clock')
    def advance(req: At):
        with writing(req.at) as db:
            dispatch.retire_commands(db, req.at)
            return {'at': read_clock(db)}

    @app.post('/handoffs')
    def issue(req: IssueRequest):
        window = req.window.domain() if req.window else None
        with writing(req.at) as db:
            return reporting.issue(db, req.name, req.destination, req.booking, window, req.at)

    @app.get('/handoffs')
    def inbox(destination: str, after: str = '', limit: Limit = 50):
        with store.transaction() as db:
            return reporting.inbox(db, destination, after, limit)

    @app.get('/handoffs/{name}')
    def deliver(name: str, destination: str):
        with store.transaction() as db:
            return reporting.read_handoff(db, name, destination)

    @app.get('/handoffs/{name}/frames/{identifier}')
    def source(name: str, identifier: int, destination: str):
        with store.transaction() as db:
            return reporting.read_source(db, name, destination, identifier)

    @app.post('/handoffs/{name}/receipt')
    def acknowledge(name: str, req: ReceiptRequest):
        with writing(req.at) as db:
            return reporting.acknowledge(db, name, req.destination, req.manifest_sha256, req.at)

    @app.get('/journal')
    def journal(after: After = 0, limit: Limit = 50, entity: str | None = None):
        with store.transaction() as db:
            return [
                {'id': row['id'], 'operation': row['op'], 'entity': row['entity'],
                 'at': row['at'], 'details': json.loads(row['data'])}
                for row in log_page(db, after, limit, entity)
            ]

    return app
