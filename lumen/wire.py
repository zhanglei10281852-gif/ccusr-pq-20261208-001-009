import base64
import binascii
import hashlib
import json
import struct
from collections.abc import Iterable
from zlib import crc32

from .model import DomainError, Event, Kind, as_integer, ensure_identifier

SYNC = b'\x9a\xe4'
HEADER = struct.Struct('<2sBBBHHHI')
TRAILER = struct.Struct('<I')
MAX_PACKET = 1024
KIND_CODE = dict(enumerate((Kind.HELLO, Kind.SUPPLY, Kind.DRAW, Kind.CONTACT, Kind.APPLIED)))
CODE_KIND = {value: key for key, value in KIND_CODE.items()}
MEASUREMENT = struct.Struct('<HHHHB')
RECEIPT = struct.Struct('<IHHI')
CONTACT = struct.Struct('<BHB')
LEGACY_HELLO = struct.Struct('<H')
MEASURE_KINDS = {Kind.SUPPLY, Kind.DRAW}


def canonical(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(obj: object) -> str:
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def raw_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def from_b64(value: str) -> bytes:
    if len(value) > MAX_PACKET * 4:
        raise DomainError('packet-too-long', '原始帧超过设备报文限制', status=413)
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise DomainError('bad-encoding', '原始帧须为 Base64', status=422) from exc


def packed(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'duplicate key {key}')
        obj[key] = value
    return obj


def object_bytes(raw: bytes) -> dict:
    def reject_constant(value):
        raise ValueError(value)
    try:
        obj = json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise DomainError('bad-payload', '报文内容不是有效的 JSON 对象', status=422) from exc
    if not isinstance(obj, dict):
        raise DomainError('bad-payload', '报文内容须为对象', status=422)
    return obj


def exact_fields(obj: dict, *expected: str) -> None:
    if set(obj) != set(expected):
        raise DomainError('bad-fields', f'需要字段 {", ".join(expected)}', status=422)


def decode_v1(kind: Kind, payload: bytes) -> dict:
    try:
        if kind in MEASURE_KINDS:
            port, mount, value, tolerance, flags = MEASUREMENT.unpack(payload)
            return {'port': port, 'mount': mount, 'mw': value, 'error_mw': tolerance, 'flags': flags}
        if kind == Kind.APPLIED:
            number, port, mount, power = RECEIPT.unpack(payload)
            return {'command': number, 'port': port, 'mount': mount, 'mw': power}
        if kind == Kind.CONTACT:
            port, mount, latch = CONTACT.unpack(payload)
            return {'port': port, 'mount': mount, 'latched': latch}
        (revision,) = LEGACY_HELLO.unpack(payload)
        return {'revision': revision}
    except struct.error as exc:
        raise DomainError('bad-size', '旧版定长载荷长度错误', status=422) from exc


def normalized(kind: Kind, data: dict) -> dict:
    if kind in MEASURE_KINDS:
        exact_fields(data, 'port', 'mount', 'mw', 'error_mw', 'flags')
        return {
            'port': as_integer(data, 'port', 0, 31),
            'mount': as_integer(data, 'mount', 1, 65535),
            'mw': as_integer(data, 'mw', 0, 60_000),
            'error_mw': as_integer(data, 'error_mw', 0, 4000),
            'flags': as_integer(data, 'flags', 0, 7),
        }
    if kind == Kind.APPLIED:
        exact_fields(data, 'command', 'port', 'mount', 'mw')
        return {
            'command': as_integer(data, 'command', 1, 2**32-1),
            'port': as_integer(data, 'port', 0, 31),
            'mount': as_integer(data, 'mount', 1, 65535),
            'mw': as_integer(data, 'mw', 0, 20_000),
        }
    if kind == Kind.CONTACT:
        exact_fields(data, 'port', 'mount', 'latched')
        return {
            'port': as_integer(data, 'port', 0, 31),
            'mount': as_integer(data, 'mount', 1, 65535),
            'latched': as_integer(data, 'latched', 0, 1),
        }
    exact_fields(data, 'revision')
    return {'revision': as_integer(data, 'revision', 1, 255)}


def serial_kind(value: int) -> Kind:
    try:
        return KIND_CODE[value]
    except KeyError as exc:
        raise DomainError('bad-kind', '设备类型码未登记', status=422) from exc


def decode(raw: bytes, device: str, wire_address: int, supported: Iterable[int]) -> Event:
    if not HEADER.size + TRAILER.size <= len(raw) <= MAX_PACKET:
        raise DomainError('bad-size', '原始报文长度错误', status=422)
    sync, version, kind_number, flags, address, boot, seq, tick = HEADER.unpack_from(raw)
    if sync != SYNC or flags != 0:
        raise DomainError('bad-header', '同步头或保留位不合法', status=422)
    if version not in supported or version not in (1, 2):
        raise DomainError('bad-version', '该设备未配置这个协议代', status=422)
    if address != wire_address or boot == 0:
        raise DomainError('address-mismatch', '报文地址或启动身份不符', status=422)
    payload = raw[HEADER.size:-TRAILER.size]
    (expect,) = TRAILER.unpack_from(raw, len(raw) - TRAILER.size)
    if crc32(raw[:-TRAILER.size]) != expect:
        raise DomainError('bad-crc', '设备原件校验未通过', status=422)
    kind = serial_kind(kind_number)
    if version == 1:
        if tick >= 2**16:
            raise DomainError('bad-tick', '旧计数器仅能给低 16 位', status=422)
        data = decode_v1(kind, payload)
    else:
        data = object_bytes(payload)
    return Event(ensure_identifier(device, '设备'), boot, seq, tick, kind, normalized(kind, data), raw_digest(raw))


def encode_v1(kind: Kind, data: dict) -> bytes:
    if kind in MEASURE_KINDS:
        return MEASUREMENT.pack(data['port'], data['mount'], data['mw'], data['error_mw'], data['flags'])
    if kind == Kind.APPLIED:
        return RECEIPT.pack(data['command'], data['port'], data['mount'], data['mw'])
    if kind == Kind.CONTACT:
        return CONTACT.pack(data['port'], data['mount'], data['latched'])
    return LEGACY_HELLO.pack(data['revision'])


def encode(version: int, address: int, boot: int, sequence: int, tick: int,
           kind: Kind, data: dict) -> bytes:
    if version not in (1, 2):
        raise DomainError('bad-version', '发送端协议代不支持', status=422)
    if not (1 <= address <= 65535 and 1 <= boot <= 65535 and 0 <= sequence <= 65535):
        raise DomainError('bad-header', '设备地址、启动或帧序不合法', status=422)
    tick_width = 16 if version == 1 else 32
    if not 0 <= tick < 2**tick_width:
        raise DomainError('bad-tick', '原生计数超宽', status=422)
    checked = normalized(kind, data)
    payload = encode_v1(kind, checked) if version == 1 else canonical(checked).encode()
    record = HEADER.pack(SYNC, version, CODE_KIND[kind], 0, address, boot, sequence, tick) + payload
    return record + TRAILER.pack(crc32(record))


def extend_counter(raw: int, reference: int, width: int) -> int:
    modulus = 1 << width
    pivot = reference % modulus
    diff = (raw - pivot) % modulus
    if diff == modulus // 2:
        raise DomainError('ambiguous-counter', '计数与参考相隔半圈')
    if diff > modulus // 2:
        diff -= modulus
    mapped = reference + diff
    if mapped < 0:
        raise DomainError('bad-counter', '不能把前世代计数算进当前轴')
    return mapped


def parse_ndjson(data: bytes, limit: int = 512) -> list[dict]:
    lines = [(i, line) for i, line in enumerate(data.splitlines(), 1) if line.strip()]
    if len(lines) > limit:
        raise DomainError('too-many-lines', f'每次通讯批次最多 {limit} 行', status=413)
    result = []
    for index, line in lines:
        try:
            result.append(object_bytes(line))
        except DomainError as exc:
            raise DomainError(exc.code, f'第 {index} 行: {exc}', status=exc.status) from exc
    return result
