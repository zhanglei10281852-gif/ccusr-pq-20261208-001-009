
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .inventory import Device
from .model import Anchor, Bound, Budget, Load, LoadStyle, Performance, Span


Seconds = Annotated[int, Field(ge=0, le=2**40)]
Identity = Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9_.:-]+$')]
Power = Annotated[int, Field(ge=0, le=60_000)]
Port = Annotated[int, Field(ge=0, le=31)]
Counter = Annotated[int, Field(ge=0, le=65535)]
PositiveCounter = Annotated[int, Field(ge=1, le=65535)]
Digest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
Wire = Annotated[str, Field(min_length=1, max_length=4096)]


class Request(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class At(Request):
    at: Seconds


class Window(Request):
    start: Seconds
    end: Seconds

    def domain(self):
        return Span(self.start, self.end)


class DeviceRequest(At):
    name: Identity
    serial: Identity
    address: PositiveCounter
    protocol: Literal[1, 2]
    role: Literal['controller', 'supply-meter', 'draw-meter']
    mount: PositiveCounter
    ports: Annotated[list[Port], Field(min_length=1, max_length=32)]
    sample_hold: Annotated[int, Field(ge=1, le=30)]
    stale_limit: Annotated[int, Field(ge=1, le=300)]

    def domain(self):
        return Device(**self.model_dump(exclude={'at', 'ports'}), ports=tuple(self.ports))


class LoadRequest(At):
    name: Identity
    device: Identity
    port: Port
    style: Literal['base', 'pulse']
    floor_mw: Power
    ceiling_mw: Power
    ramp_mw: Power
    run_ticks: Annotated[int, Field(ge=1, le=120)]
    rest_ticks: Annotated[int, Field(ge=0, le=120)]

    def domain(self):
        return Load(**self.model_dump(exclude={'at', 'style'}), style=LoadStyle(self.style))


class BootRequest(At):
    generation: PositiveCounter
    local: Annotated[int, Field(ge=0, le=2**32-1)]
    common_lo: Seconds
    common_hi: Seconds
    error_ppm: Annotated[int, Field(ge=0, le=10_000)]
    first_seq: Counter

    def domain(self):
        return Anchor(self.generation, self.local, Bound(self.common_lo, self.common_hi), self.error_ppm)


class BudgetRequest(At):
    source: Identity
    window: Window
    dependable_mw: Power
    maximum_mw: Power

    def domain(self):
        return Budget(self.window.domain(), self.dependable_mw, self.maximum_mw, self.source)


class BookingRequest(At):
    name: Identity
    load: Identity
    window: Window
    goal_mw: Power
    minimum_mw: Power
    priority: Annotated[int, Field(ge=0, le=100)]

    def domain(self):
        return Performance(self.name, self.load, self.window.domain(), self.goal_mw,
                           self.minimum_mw, self.priority)


class MeterRequest(At):
    load: Identity
    device: Identity
    port: Port


class DraftRequest(At):
    name: Identity
    window: Window


class PollRequest(At):
    boot: PositiveCounter


class Frame(At):
    raw: Wire


class FrameDelivery(Frame):
    device: Identity


class BundleRequest(Request):
    frames: Annotated[list[FrameDelivery], Field(min_length=1, max_length=512)]


class IssueRequest(At):
    name: Identity
    destination: Identity
    booking: Identity
    window: Window | None = None


class ReceiptRequest(At):
    destination: Identity
    manifest_sha256: Digest
