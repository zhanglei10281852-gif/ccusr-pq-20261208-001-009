
from collections import deque
from dataclasses import dataclass

from .inventory import Device
from .model import DomainError, Kind, Load, Span
from .wire import encode, packed


class FrameSource:
    def __init__(self, device: Device, generation: int, tick: int, local: int, first_seq: int):
        device.validate()
        self.device = device
        self.reset(generation, tick, local, first_seq, starting=True)

    def reset(self, generation, tick, local=0, first_seq=0, *, starting=False):
        if not starting and (tick < self.clock or generation == self.generation):
            raise DomainError('board-reset', '重启需采用新启动身份并保持共同时间递增')
        self.clock = self.origin = tick
        self.local = local
        self.generation = generation
        self.sequence = first_seq

    def anchor(self, tolerance=0, drift=0):
        return {
            'at': self.origin, 'generation': self.generation, 'local': self.local,
            'common_lo': max(0, self.origin-tolerance), 'common_hi': self.origin+tolerance,
            'first_seq': self.sequence, 'error_ppm': drift,
        }

    def frame(self, kind, tick, data):
        if tick < self.clock:
            raise DomainError('board-time', '实物不会倒回计数；若需迟报请延迟已生成的原件')
        self.clock = tick
        mask = (1 << self.device.tick_width)-1
        wire = encode(self.device.protocol, self.device.address, self.generation, self.sequence,
                      (self.local+tick-self.origin) & mask, kind, data)
        self.sequence = (self.sequence+1) & 65535
        return packed(wire)

    def measure(self, kind, port, tick, mw, tolerance=0, flags=1):
        if port not in self.device.ports or kind not in (Kind.SUPPLY, Kind.DRAW):
            raise DomainError('board-meter', '计量原件与传感器不符')
        return self.frame(kind, tick, {'port': port, 'mount': self.device.mount, 'mw': mw,
                                       'error_mw': tolerance, 'flags': flags})

    def hello(self, tick):
        return self.frame(Kind.HELLO, tick, {'revision': self.device.protocol})


@dataclass(frozen=True)
class Lease:
    number: int
    window: Span
    power_mw: int

    @classmethod
    def parse(cls, payload, source, port):
        observed = payload['device'], payload['boot'], payload['mount'], payload['port']
        expected = source.device.name, source.generation, source.device.mount, port
        if observed != expected or payload['state'] != 'offered':
            raise DomainError('wrong-lease', '领取原件的通道、装配或启动身份不符')
        return cls(payload['command'], Span(*payload['window']), payload['mw'])


@dataclass(frozen=True)
class BoardDecision:
    port: int
    power_mw: int
    raw: str | None
    reason: str


class Channel:
    def __init__(self, load: Load):
        load.validate()
        self.load = load
        self.level = 0
        self.on_ticks = 0
        self.rest_until = 0
        self.latched = False
        self.lease = None

    def down(self, tick):
        if self.level:
            self.rest_until = tick + self.load.rest_ticks
        self.level = 0
        self.on_ticks = 0
        self.lease = None

    def qualifies(self, lease: Lease, tick: int, available: int):
        if not lease.window.contains(tick):
            return 'outside-lease'
        if not self.latched:
            return 'latch-open'
        if not self.load.floor_mw <= lease.power_mw <= self.load.ceiling_mw:
            return 'power-profile'
        if abs(lease.power_mw-self.level) > self.load.ramp_mw:
            return 'ramp-limit'
        if tick < self.rest_until:
            return 'recovery-time'
        if self.on_ticks >= self.load.run_ticks:
            return 'runtime-limit'
        if lease.power_mw > available:
            return 'bus-limit'
        return None

    def hold(self, tick, current_budget):
        if self.lease is None:
            return
        if self.qualifies(self.lease, tick, current_budget):
            self.down(tick)
        else:
            self.on_ticks += 1


class Board:
    def __init__(self, source: FrameSource, loads: list[Load]):
        if source.device.role != 'controller':
            raise DomainError('board-role', '板卡模拟器需要控制器配置')
        self.source = source
        self.last_step = source.clock-1
        self.channels = {}
        self.applied = set()
        for load in loads:
            if (load.device != source.device.name or load.port not in source.device.ports
                    or load.port in self.channels):
                raise DomainError('board-port', '模拟板的通道分配不一致')
            self.channels[load.port] = Channel(load)

    def latch(self, port, tick, latched):
        item = self.channels[port]
        item.latched = latched
        if not latched:
            item.down(tick)
        return self.source.frame(Kind.CONTACT, tick, {'port': port, 'mount': self.source.device.mount,
                                                      'latched': int(latched)})

    def restart(self, generation, tick, local=0):
        self.source.reset(generation, tick, local)
        self.applied.clear()
        self.last_step = tick-1
        for channel in self.channels.values():
            channel.down(tick)
            channel.latched = False

    def advance_before(self, tick):
        if tick <= self.last_step:
            raise DomainError('board-tick', '同一硬件刻度只处理一组领取结果')
        if tick-self.last_step > 1:
            for channel in self.channels.values():
                channel.down(self.last_step+1)

    def current_draw(self):
        return sum(channel.level for channel in self.channels.values())

    def step(self, tick, offers, guaranteed_mw):
        self.advance_before(tick)
        parsed = {}
        for row in offers:
            port = row['port']
            if port not in self.channels or port in parsed:
                raise DomainError('board-port', '下发集含未知或重复通道')
            parsed[port] = Lease.parse(row, self.source, port)
        for port, item in self.channels.items():
            if port not in parsed:
                item.hold(tick, guaranteed_mw - self.current_draw() + item.level)
            elif item.lease and item.lease.window.end < tick:
                item.down(tick)
        decisions = []
        for port in sorted(self.channels):
            item = self.channels[port]
            if port in parsed:
                result = self.switch(port, tick, parsed[port], guaranteed_mw - self.current_draw() + item.level)
            else:
                result = BoardDecision(port, item.level, None, 'holding' if item.level else 'idle')
            decisions.append(result)
        self.last_step = tick
        return decisions

    def switch(self, port, tick, lease, remaining):
        item = self.channels[port]
        reason = item.qualifies(lease, tick, remaining)
        if reason:
            item.hold(tick, remaining)
            return BoardDecision(port, item.level, None, reason)
        if lease.number in self.applied and item.lease != lease:
            item.hold(tick, remaining)
            return BoardDecision(port, item.level, None, 'terminal-lease')
        item.level = lease.power_mw
        item.lease = lease
        item.on_ticks += 1
        if lease.number in self.applied:
            return BoardDecision(port, item.level, None, 'holding')
        self.applied.add(lease.number)
        raw = self.source.frame(Kind.APPLIED, tick, {'command': lease.number, 'port': port,
                                                     'mount': self.source.device.mount, 'mw': item.level})
        return BoardDecision(port, item.level, raw, 'adopted')

    def draw(self, port, tick, tolerance=0):
        return self.source.measure(Kind.DRAW, port, tick, self.channels[port].level, tolerance)


@dataclass(frozen=True, order=True)
class Delivery:
    at: int
    device: str
    raw: str


class Outbox:
    def __init__(self):
        self.pending = deque()

    def route(self, device, frame, received_at):
        delivery = Delivery(received_at, device, frame)
        self.pending.append(delivery)
        return delivery

    def ready(self, now):
        ready = sorted(item for item in self.pending if item.at <= now)
        return [dict(at=item.at, raw=item.raw, device=item.device) for item in ready]

    def confirm(self, through, result):
        expected = len(self.ready(through))
        if len(result['events']) != expected:
            raise DomainError('delivery-incomplete', '收到的提交回执不覆盖全部待送原件')
        self.pending = deque(item for item in self.pending if item.at > through)
