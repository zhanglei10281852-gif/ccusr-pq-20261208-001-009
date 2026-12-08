
from dataclasses import asdict
from pathlib import Path

from fastapi.testclient import TestClient

from .api import create_app
from .board import Board, FrameSource, Outbox
from .inventory import Device
from .model import Kind, Load, LoadStyle
from .verify import inspect_package
from .wire import digest


def call(client, path, payload=None, params=None):
    if payload is None:
        response = client.get(path, params=params)
    else:
        response = client.post(path, json=payload)
    if not response.is_success:
        raise RuntimeError(f'{path} ({response.status_code}): {response.text}')
    return response.json()


def setup(client):
    equipment = [
        Device('sun', 'W-11', 11, 2, 'supply-meter', 21, (0,), 3, 5),
        Device('tags', 'W-12', 12, 1, 'controller', 22, (1,), 2, 5),
        Device('strip', 'W-13', 13, 2, 'controller', 23, (1,), 2, 5),
        Device('witness', 'W-14', 14, 2, 'draw-meter', 24, (1, 2), 2, 5),
    ]
    sources = {}
    for device in equipment:
        call(client, '/devices', dict(asdict(device), at=0))
        local = 65533 if device.protocol == 1 else 0
        source = FrameSource(device, 1, 0, local, 65534)
        sources[device.name] = source
        call(client, f'/devices/{device.name}/boots', source.anchor())
        call(client, f'/devices/{device.name}/frames', {'at': 0, 'raw': source.hello(0)})
    outline = Load('outline', 'tags', 1, LoadStyle.BASE, 120, 200, 200, 14, 0)
    sparkle = Load('sparkle', 'strip', 1, LoadStyle.PULSE, 50, 150, 150, 5, 2)
    for number, load in enumerate((outline, sparkle), start=1):
        call(client, '/loads', dict(asdict(load), at=0))
        call(client, '/meters', {'at': 0, 'load': load.name, 'device': 'witness', 'port': number})
    devices = {load.device: Board(sources[load.device], [load]) for load in (outline, sparkle)}
    return sources, devices


def book_show(client):
    call(client, '/forecasts', {'at': 1, 'source': 'ceiling', 'window': {'start': 4, 'end': 12},
                                'dependable_mw': 310, 'maximum_mw': 340})
    for name, load, start, end, goal, minimum, priority in (
        ('tour', 'outline', 4, 10, 200, 120, 90),
        ('flash', 'sparkle', 5, 8, 150, 50, 50),
    ):
        call(client, '/bookings', {'at': 1, 'name': name, 'load': load, 'window': {'start': start, 'end': end},
                                   'goal_mw': goal, 'minimum_mw': minimum, 'priority': priority})
    draft = call(client, '/plans', {'at': 1, 'name': 'morning', 'window': {'start': 4, 'end': 10}})
    if not draft['feasible']:
        raise RuntimeError('馆员工单未获得最低供能承诺')
    return call(client, '/plans/morning/release', {'at': 2})


def readings(client, source, tick, measured):
    frame = source.measure(Kind.SUPPLY, 0, tick, measured, 10)
    return call(client, '/devices/sun/frames', {'at': tick, 'raw': frame})


def withhold_then_run(client, sources, devices, database):
    track = []
    archive = Outbox()
    for tick, capacity in ((4, 320), (5, 280), (6, 320), (7, 320), (8, 320), (9, 320)):
        if tick == 6:
            client = TestClient(create_app(database))
        supply = readings(client, sources['sun'], tick, capacity)
        captures = []
        for port, name in enumerate(('tags', 'strip'), start=1):
            board = devices[name]
            contact = board.latch(1, tick, True)
            call(client, f'/devices/{name}/frames', {'at': tick, 'raw': contact})
            response = call(client, f'/devices/{name}/poll', {'at': tick, 'boot': 1})
            active = call(client, '/plans/morning/commands')
            offered = {row['command'] for row in active if row['state'] == 'offered'}
            if any(offer['command'] not in offered for offer in response['offers']):
                raise RuntimeError('未提交的领取指令被发送到板卡')
            decision, = board.step(tick, response['offers'], capacity-10)
            if decision.raw:
                accepted = call(client, f'/devices/{name}/frames', {'at': tick, 'raw': decision.raw})
                retry = call(client, f'/devices/{name}/frames', {'at': tick, 'raw': decision.raw})
                if accepted['outcome'] != 'apply-confirmed' or not retry['duplicate'] or accepted['id'] != retry['id']:
                    raise RuntimeError('重复回证改变了现场采用')
            captures.append(decision.power_mw)
            track.append({'at': tick, 'device': name, 'power_mw': decision.power_mw,
                          'gate': response['withheld'], 'supply_event': supply['id']})
            meter_frame = sources['witness'].measure(Kind.DRAW, port, tick, decision.power_mw)
            archive.route('witness', meter_frame, tick)
        if sum(captures) > capacity-10:
            raise RuntimeError('两类设备的实际输出超出实测下界')
        observed = call(client, '/frames/bundle', {'frames': archive.ready(tick)})
        archive.confirm(tick, observed)
    return client, track


def finish_show(client):
    call(client, '/clock', {'at': 10})
    report = call(client, '/bookings/tour/report')
    if report['measurement']['observed_energy_mj'] != [1200, 1200]:
        raise RuntimeError('独立仪表未证实展签用电')
    if not report['adoption']['complete'] or not report['settlement_ready']:
        raise RuntimeError('展签未形成可核查的连续采用')
    issued = call(client, '/handoffs', {'at': 10, 'name': 'tour-office', 'destination': 'class-office',
                                       'booking': 'tour'})
    query = {'destination': 'class-office'}
    packet = call(client, '/handoffs/tour-office', params=query)
    readings = [call(client, f'/handoffs/tour-office/frames/{item["event"]}', params=query)
                for item in packet['manifest']['sources']]
    checked = inspect_package(packet, readings, 'class-office', issued['manifest_sha256'])
    ack = call(client, '/handoffs/tour-office/receipt',
               {'at': 11, 'destination': 'class-office', 'manifest_sha256': checked['manifest_sha256']})
    return {'report': report, 'receipt': ack, 'package': {'handoff': packet, 'frames': readings},
            'checked': checked}


def run_exercise(database: Path):
    with TestClient(create_app(database)) as client:
        if call(client, '/status')['records']['installations']:
            raise RuntimeError('现场演练需要空白数据库')
        sources, devices = setup(client)
        release = book_show(client)
        restarted, track = withhold_then_run(client, sources, devices, database)
        try:
            if not any(entry['gate'] and entry['at'] == 5 and entry['device'] == 'strip' for entry in track):
                raise RuntimeError('现场掉功率没有改变闪光支路的领取资格')
            result = finish_show(restarted)
            return {'plan': release['name'], 'audit': digest(track), 'live': track,
                    'state': result['receipt']['state'], **result}
        finally:
            restarted.close()
