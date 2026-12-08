from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class DomainError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = code
        self.status = status


class Kind(StrEnum):
    SUPPLY = 'supply'
    DRAW = 'draw'
    CONTACT = 'contact'
    APPLIED = 'applied'
    HELLO = 'hello'


class LoadStyle(StrEnum):
    BASE = 'base'
    PULSE = 'pulse'


class CommandState(StrEnum):
    QUEUED = 'queued'
    OFFERED = 'offered'
    APPLIED = 'applied'
    EXPIRED = 'expired'
    CANCELED = 'canceled'


class PlanState(StrEnum):
    DRAFT = 'draft'
    RELEASED = 'released'
    CLOSED = 'closed'


@dataclass(frozen=True, order=True)
class Span:
    start: int
    end: int

    def __post_init__(self):
        if self.start < 0 or self.start >= self.end:
            raise DomainError('bad-span', '窗口起止必须递增', status=422)

    @property
    def length(self) -> int:
        return self.end - self.start

    def encloses(self, other: 'Span') -> bool:
        return self.start <= other.start and other.end <= self.end

    def overlaps(self, other: 'Span') -> bool:
        return self.start < other.end and other.start < self.end

    def contains(self, tick: int) -> bool:
        return self.start <= tick < self.end

    def intersection(self, other: 'Span') -> 'Span | None':
        a, b = max(self.start, other.start), min(self.end, other.end)
        return Span(a, b) if a < b else None

    def as_list(self) -> list[int]:
        return [self.start, self.end]


@dataclass(frozen=True)
class Bound:
    lo: int
    hi: int

    def __post_init__(self):
        if self.lo > self.hi:
            raise DomainError('bad-bound', '上下界顺序错误', status=422)

    def as_list(self) -> list[int]:
        return [self.lo, self.hi]

    def plus(self, other: 'Bound') -> 'Bound':
        return Bound(self.lo + other.lo, self.hi + other.hi)

    def scale(self, value: int) -> 'Bound':
        low, high = sorted((self.lo * value, self.hi * value))
        return Bound(low, high)

    def union(self, other: 'Bound') -> 'Bound':
        return Bound(min(self.lo, other.lo), max(self.hi, other.hi))


@dataclass(frozen=True)
class Event:
    device: str
    boot: int
    sequence: int
    tick: int
    kind: Kind
    data: dict[str, Any]
    wire: str


@dataclass(frozen=True)
class Anchor:
    index: int
    local: int
    common: Bound
    error_ppm: int

    def __post_init__(self):
        if self.index <= 0 or self.local < 0 or self.common.lo < 0:
            raise DomainError('bad-anchor', '时钟锚标识或计数错误', status=422)
        if not 0 <= self.error_ppm <= 10_000:
            raise DomainError('bad-anchor', '时钟误差超出台架约定', status=422)

    def map(self, local: int) -> Bound:
        delta = local - self.local
        drift = (abs(delta) * self.error_ppm + 999_999) // 1_000_000
        return Bound(max(0, self.common.lo + delta - drift),
                     max(0, self.common.hi + delta + drift))


@dataclass(frozen=True)
class Load:
    name: str
    device: str
    port: int
    style: LoadStyle
    floor_mw: int
    ceiling_mw: int
    ramp_mw: int
    run_ticks: int
    rest_ticks: int

    def validate(self) -> None:
        if not 0 <= self.port <= 31 or self.floor_mw < 0:
            raise DomainError('bad-load', '通道或最低功率超限', status=422)
        if not self.floor_mw <= self.ceiling_mw <= 20_000:
            raise DomainError('bad-load', '展台负载上界错误', status=422)
        if not 1 <= self.ramp_mw <= self.ceiling_mw:
            raise DomainError('bad-load', '爬升幅度错误', status=422)
        if self.run_ticks < 1 or self.rest_ticks < 0:
            raise DomainError('bad-load', '运行或间隔约束错误', status=422)
        if self.style == LoadStyle.PULSE and not self.rest_ticks:
            raise DomainError('bad-load', '闪光负载须声明恢复间隔', status=422)


@dataclass(frozen=True)
class Budget:
    window: Span
    dependable_mw: int
    maximum_mw: int
    source: str


@dataclass(frozen=True)
class Performance:
    name: str
    load: str
    window: Span
    goal_mw: int
    minimum_mw: int
    priority: int

    def validate(self, target: Load) -> None:
        if not target.floor_mw <= self.minimum_mw <= self.goal_mw <= target.ceiling_mw:
            raise DomainError('bad-performance', '课程功率和通道配置不符', status=422)
        if not 0 <= self.priority <= 100 or self.window.length > 48:
            raise DomainError('bad-performance', '演示长度或优先级错误', status=422)


@dataclass(frozen=True)
class Cell:
    tick: int
    load: str
    booking: str
    power_mw: int
    grade: str


@dataclass(frozen=True)
class Claim:
    load: str
    booking: str
    window: Span
    power_mw: int
    grade: str


def ensure_identifier(value: str, label: str) -> str:
    allowed = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:'
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or any(c not in allowed for c in value):
        raise DomainError('bad-id', f'{label}标识不合法', status=422)
    return value


def as_integer(obj: dict, key: str, low: int, high: int) -> int:
    value = obj.get(key)
    if type(value) is not int or not low <= value <= high:
        raise DomainError('bad-field', f'{key} 必须在 [{low}, {high}] 内', status=422)
    return value
