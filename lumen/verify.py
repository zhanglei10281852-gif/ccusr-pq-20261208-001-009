
from collections.abc import Iterable
import hmac

from .model import DomainError, Kind, Span
from .wire import decode, digest, from_b64, raw_digest


def reject(message):
    raise DomainError('invalid-package', message, status=422)


def verify_scope(report):
    scope = Span(*report['window'])
    booking = report['booking']['window']
    if not Span(booking['start'], booking['end']).encloses(scope):
        reject('报告时段超出原预约')
    if report['known_at'] < scope.end or not report['ended']:
        reject('签发的报告超前于现场时钟')
    return scope


def check_adoption(value, scope):
    ids = set()
    intervals = []
    for item in value['confirmed']:
        span = Span(*item['span'])
        if not scope.encloses(span) or span.start < (intervals[-1].end if intervals else scope.start):
            reject('采用证据区间无序、重叠或越界')
        intervals.append(span)
        ids.add(item['raw_event'])
    amount = sum(span.length for span in intervals)
    gaps = []
    cursor = scope.start
    for part in intervals:
        if part.start > cursor:
            gaps.append([cursor, part.start])
        cursor = part.end
    if cursor < scope.end:
        gaps.append([cursor, scope.end])
    if not amount or gaps != value['unknown'] or value['confirmed_ticks'] != amount:
        reject('采用区间和未确认范围无法对账')
    if value['complete'] != (amount == scope.length):
        reject('采用完成状态与区段不符')
    return ids


def check_measurement(value, scope):
    if value['window'] != scope.as_list() or value['missing']:
        reject('实耗范围与交接声明不符')
    low = high = 0
    cursor = scope.start
    ids = set()
    for segment in value['points']:
        walk = Span(*segment['span'])
        if walk.start != cursor or not scope.encloses(walk):
            reject('实耗区间无法连续对账')
        lower, upper = segment['power_mw']
        if not 0 <= lower <= upper or not segment['events']:
            reject('实耗区间没有有效上下界及计量证据')
        ids.update(segment['events'])
        low += lower*walk.length
        high += upper*walk.length
        cursor = walk.end
    if value['observed_energy_mj'] != [low, high] or cursor != scope.end:
        reject('实耗区间积算和交接总量不符')
    if not value['complete'] or value['covered_ticks'] != scope.length:
        reject('实耗完成状态与区段不符')
    return ids


def expected_sources(manifest):
    report = manifest['report']
    if not report['settlement_ready']:
        reject('签发对象缺少结算资格')
    scope = verify_scope(report)
    channels = {
        'adoption': check_adoption(report['adoption'], scope),
        'draw': check_measurement(report['measurement'], scope),
    }
    actual = {}
    for entry in manifest['sources']:
        identifier = entry['event']
        if identifier in actual:
            reject('原件目录存在重复身份')
        uses = {kind for kind, identifiers in channels.items() if identifier in identifiers}
        if not uses or set(entry['uses']) != uses:
            reject('原件目录用途和报告区段不符')
        actual[identifier] = entry
    if set(actual) != set().union(*channels.values()):
        reject('原件目录遗漏报告引用')
    for entry in report['adoption']['confirmed']:
        if actual[entry['raw_event']]['sha256'] != entry['sha256']:
            reject('采用记录的指纹与原件目录不一致')
    return actual


def check_frame(frame, reference, known_at):
    if frame['device'] != reference['device'] or frame['kind'] != reference['kind']:
        reject('原件设备或用途和目录不一致')
    if frame['received'] > known_at:
        reject('原件在交接所用时刻之后才收到')
    blob = from_b64(frame['raw'])
    if raw_digest(blob) != reference['sha256'] or frame['sha256'] != reference['sha256']:
        reject('原件字节和已签发指纹不一致')
    if len(blob) < 9:
        reject('原件头不完整')
    device, version, address = frame['device'], blob[2], int.from_bytes(blob[5:7], 'little')
    parsed = decode(blob, device, address, (version,))
    if (parsed.kind.value, parsed.boot, parsed.sequence, parsed.data) != (
        frame['kind'], frame['boot'], frame['native_seq'], frame['payload'],
    ):
        reject('原件转录与原始二进制不一致')
    if 'draw' in reference['uses'] and parsed.kind != Kind.DRAW:
        reject('实耗证据不是计量帧')
    if 'adoption' in reference['uses'] and parsed.kind != Kind.APPLIED:
        reject('采用证据不是回执帧')
    return parsed


def inspect_package(handoff: dict, frames: Iterable[dict], destination: str, checksum: str):
    try:
        return inspect_checked(handoff, frames, destination, checksum)
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise DomainError('invalid-package', '交接包结构不完整') from exc


def inspect_checked(handoff, frames, destination, checksum):
    manifest = handoff['manifest']
    if manifest['version'] != 1 or manifest['destination'] != destination or handoff['destination'] != destination:
        reject('交接包版本或收件端不符')
    if digest(manifest) != handoff['manifest_sha256'] or not hmac.compare_digest(digest(manifest), checksum):
        reject('交接清单与收件端持有的原件指纹不一致')
    table = expected_sources(manifest)
    confirmed = {}
    for frame in frames:
        number = frame['id']
        if number in confirmed or number not in table:
            reject('原件超出签发范围，或同一原件被重复打包')
        confirmed[number] = check_frame(frame, table[number], manifest['report']['known_at'])
    if set(confirmed) != set(table):
        reject('交接包缺少可独立核查的原件')
    for item in manifest['report']['adoption']['confirmed']:
        packet = confirmed[item['raw_event']]
        if packet.data['command'] != item['command'] or packet.data['mw'] != item['mw']:
            reject('采用回执未覆盖交接声称的指令或功率')
    return {'destination': destination, 'manifest_sha256': checksum,
            'events_verified': len(confirmed), 'coverage': manifest['report']['window']}
