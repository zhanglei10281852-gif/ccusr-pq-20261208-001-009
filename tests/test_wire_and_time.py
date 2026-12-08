
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from zlib import crc32

from lumen import inventory, telemetry, timeline, wire
from lumen.inventory import Device
from lumen.model import Anchor, Bound, DomainError, Kind, Span
from lumen.storage import Store


def sample(port=0, mount=9, power=320, tolerance=5, flags=1):
    return {'port': port, 'mount': mount, 'mw': power, 'error_mw': tolerance, 'flags': flags}


def encode_frame(version, seq, local, data, boot=1, address=22, kind=Kind.SUPPLY):
    return wire.encode(version, address, boot, seq, local, kind, data)


class WireTests(unittest.TestCase):
    def test_versions_have_equivalent_meaning_and_distinct_originals(self):
        data = sample()
        first = encode_frame(1, 20, 21, data)
        second = encode_frame(2, 20, 21, data)
        self.assertNotEqual(first, second)
        for version, original in enumerate((first, second), 1):
            with self.subTest(version=version):
                event = wire.decode(original, 'm', 22, (version,))
                self.assertEqual(event.kind, Kind.SUPPLY)
                self.assertEqual(event.data, data)
                self.assertEqual(event.sequence, 20)
                self.assertEqual(event.tick, 21)
                self.assertEqual(event.wire, wire.raw_digest(original))

    def test_address_and_header_must_match_configuration(self):
        original = encode_frame(1, 1, 0, sample())
        with self.assertRaises(DomainError) as error:
            wire.decode(original, 'm', 23, (1,))
        self.assertEqual(error.exception.code, 'address-mismatch')
        with self.assertRaises(DomainError) as error:
            wire.decode(original, 'm', 22, (2,))
        self.assertEqual(error.exception.code, 'bad-version')
        with self.assertRaises(DomainError) as error:
            wire.decode(b'xx'+original[2:], 'm', 22, (1,))
        self.assertEqual(error.exception.code, 'bad-header')

    def test_payload_corruption_is_not_a_new_frame(self):
        original = bytearray(encode_frame(1, 1, 0, sample()))
        original[wire.HEADER.size+4] ^= 1
        with self.assertRaises(DomainError) as error:
            wire.decode(bytes(original), 'm', 22, (1,))
        self.assertEqual(error.exception.code, 'bad-crc')

    def encode_unchecked(self, text):
        original = encode_frame(2, 1, 0, sample())
        raw = original[:wire.HEADER.size]+text
        return raw+wire.TRAILER.pack(crc32(raw))

    def test_new_protocol_rejects_duplicate_keys_and_boolean_power(self):
        duplicate = b'{"port":0,"mount":9,"mw":10,"mw":320,"error_mw":5,"flags":1}'
        boolean = b'{"port":0,"mount":9,"mw":true,"error_mw":5,"flags":1}'
        for item in (duplicate, boolean):
            with self.subTest(item=item):
                with self.assertRaises(DomainError):
                    wire.decode(self.encode_unchecked(item), 'm', 22, (2,))

    def test_new_protocol_rejects_unknown_fields_and_missing_flags(self):
        extra = b'{"port":0,"mount":9,"mw":10,"error_mw":5,"flags":1,"extra":7}'
        missing = b'{"port":0,"mount":9,"mw":10,"error_mw":5}'
        for item in (extra, missing):
            with self.subTest(item=item):
                with self.assertRaises(DomainError) as error:
                    wire.decode(self.encode_unchecked(item), 'm', 22, (2,))
                self.assertEqual(error.exception.code, 'bad-fields')

    def test_wrap_resolves_both_directions_and_rejects_half_range(self):
        self.assertEqual(wire.extend_counter(0, 65535, 16), 65536)
        self.assertEqual(wire.extend_counter(65535, 65536, 16), 65535)
        with self.assertRaises(DomainError):
            wire.extend_counter(32768, 0, 16)

    def test_base64_corruption_and_ndjson_nonobject(self):
        original = encode_frame(2, 1, 0, sample())
        self.assertEqual(wire.from_b64(wire.packed(original)), original)
        with self.assertRaises(DomainError):
            wire.from_b64('%%%%')
        with self.assertRaises(DomainError):
            wire.parse_ndjson(b'{"device":"m"}\n[]\n')
        self.assertEqual(wire.parse_ndjson(b'\n{"device":"m"}\n'), [{'device': 'm'}])

    def test_anchor_includes_drift_and_never_goes_below_epoch(self):
        anchor = Anchor(1, 100, Bound(30, 32), 100)
        self.assertEqual(anchor.map(100), Bound(30, 32))
        self.assertEqual(anchor.map(101), Bound(30, 34))
        self.assertEqual(anchor.map(98), Bound(27, 31))
        self.assertEqual(anchor.map(1), Bound(0, 0))


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name)/'edge.db')
        self.device = Device('meter', 'serial-1', 22, 1, 'supply-meter', 9, (0,), 4, 10)
        with self.store.transaction(write=True) as db:
            inventory.register_device(db, self.device, 10)
            inventory.establish_boot(db, 'meter', Anchor(1, 65533, Bound(10, 10), 0), 65534, 10)

    def ingest(self, seq, tick, received, *, boot=1, payload=None):
        raw = encode_frame(1, seq, tick, payload or sample(), boot=boot)
        with self.store.transaction(write=True) as db:
            return telemetry.ingest(db, 'meter', raw, received)

    def assert_failure(self, code, operation, *args, **kwargs):
        with self.assertRaises(DomainError) as error:
            operation(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_out_of_order_delivery_near_dual_wrap_uses_native_order(self):
        old = self.ingest(65534, 65533, 10)
        newest = self.ingest(0, 0, 13)
        middle = self.ingest(65535, 65534, 14)
        self.assertEqual([old['seq'], newest['seq'], middle['seq']], [65534, 65536, 65535])
        self.assertEqual(newest['time'], [13, 13])
        self.assertEqual(middle['time'], [11, 11])
        with self.store.transaction() as db:
            boot = inventory.current_boot(db, 'meter')
            self.assertEqual((boot['high_seq'], boot['high_local']), (65536, 65536))

    def test_identical_concurrent_frames_have_one_persistent_identity(self):
        with ThreadPoolExecutor(max_workers=4) as workers:
            events = list(workers.map(lambda _: self.ingest(65534, 65533, 10), range(8)))
        self.assertEqual(len({row['id'] for row in events}), 1)
        self.assertEqual(sum(not row['duplicate'] for row in events), 1)
        with self.store.transaction() as db:
            self.assertEqual(len(telemetry.history(db, 'meter', 0, 100)), 1)

    def test_sequence_conflict_does_not_change_persisted_bytes(self):
        first = self.ingest(65534, 65533, 10)
        self.assert_failure('sequence-conflict', self.ingest, 65534, 65533, 11, payload=sample(power=999))
        with self.store.transaction() as db:
            raw = telemetry.export_event(db, first['id'])
        self.assertEqual(raw['payload']['mw'], 320)
        self.assertEqual(raw['received'], 10)
        self.assertEqual(raw['sha256'], first['sha256'])

    def test_reorder_must_match_tick_order_on_both_sides(self):
        self.ingest(65534, 65533, 10)
        self.ingest(0, 65535, 13)
        self.assert_failure('clock-order-conflict', self.ingest, 65535, 0, 13)
        middle = self.ingest(65535, 65534, 13)
        self.assertEqual(middle['seq'], 65535)
        self.assert_failure('clock-order-conflict', self.ingest, 1, 65534, 14)

    def test_open_boot_superseded_leaves_late_old_evidence_observable(self):
        self.ingest(65534, 65533, 10)
        with self.store.transaction(write=True) as db:
            inventory.establish_boot(db, 'meter', Anchor(2, 9, Bound(14, 14), 0), 1, 14)
        old = self.ingest(65535, 65534, 15)
        late = self.ingest(0, 1, 15)
        new = self.ingest(1, 9, 15, boot=2, payload=sample(power=240))
        self.assertEqual(old['outcome'], 'historical')
        self.assertEqual(late['outcome'], 'outside-boot')
        self.assertEqual(new['outcome'], 'current')
        with self.store.transaction() as db:
            self.assertEqual(timeline.current_supply(db, 15, 15)['range_mw'], [235, 245])
            old_scope = timeline.coverage(db, self.device, 0, Kind.SUPPLY, Span(10, 14), 15)
        self.assertTrue(all(row.generation == 1 for row in old_scope))

    def test_ambiguous_clock_and_quality_cut_off_stale_support(self):
        good = telemetry.Observation(1, 'meter', 0, 1, 1, Bound(10, 11), sample())
        weak = telemetry.Observation(2, 'meter', 0, 1, 2, Bound(13, 14), sample(flags=3))
        next_good = telemetry.Observation(3, 'meter', 0, 1, 3, Bound(15, 16), sample(power=200))
        scope = Span(10, 20)
        parts = timeline.build_segments([weak, next_good, good], scope, 5, {1: 18})
        result = timeline.timeline_account(parts, scope)
        self.assertEqual(result['covered_ticks'], 4)
        self.assertEqual(result['missing'], [[10, 11], [13, 16], [18, 20]])
        self.assertEqual(result['observed_energy_mj'], [1020, 1060])
        self.assertFalse(result['complete'])

    def test_late_received_measurement_changes_only_later_readback(self):
        self.ingest(65534, 65533, 10)
        self.ingest(65535, 65535, 15, payload=sample(power=300))
        with self.store.transaction() as db:
            before = timeline.coverage(db, self.device, 0, Kind.SUPPLY, Span(10, 17), 14)
            after = timeline.coverage(db, self.device, 0, Kind.SUPPLY, Span(10, 17), 15)
        self.assertEqual([row.event_id for row in before], [1])
        self.assertEqual([row.event_id for row in after], [1, 2])
        self.assertEqual(after[-1].range_mw, Bound(295, 305))

    def test_wrong_mount_rejected_before_mutation(self):
        self.assert_failure('wrong-installation', self.ingest, 65534, 65533, 10, payload=sample(mount=10))
        accepted = self.ingest(65534, 65533, 10)
        self.assertFalse(accepted['duplicate'])
        self.assertEqual(accepted['id'], 1)

    def test_independent_meter_capacity_is_not_additive(self):
        other = replace(self.device, name='other', serial='serial-2', address=23)
        raw = encode_frame(1, 65534, 65533, sample(power=200), address=23)
        self.ingest(65534, 65533, 10)
        with self.store.transaction(write=True) as db:
            inventory.register_device(db, other, 10)
            inventory.establish_boot(db, 'other', Anchor(1, 65533, Bound(10, 10), 0), 65534, 10)
            second = telemetry.ingest(db, 'other', raw, 10)
            available = timeline.current_supply(db, 10, 10)
        self.assertEqual(available['range_mw'], [195, 325])
        self.assertEqual(available['events'], [1, second['id']])
