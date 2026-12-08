
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from lumen.api import create_app
from lumen.exercise import book_show, call, finish_show, readings, run_exercise, setup, withhold_then_run
from lumen.model import Kind
from lumen.verify import inspect_package
from lumen.wire import packed


class Fixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)/'unit.sqlite3'
        self.client = TestClient(create_app(self.path))
        self.addCleanup(self.client.close)
        self.sources, self.boards = setup(self.client)

    def check_error(self, path, fields, code, status=409):
        response = self.client.post(path, json=fields)
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()['code'], code)
        return response.json()

    def forecast(self, authority, power, at=1):
        return call(self.client, '/forecasts', {'at': at, 'source': authority, 'window': {'start': 4, 'end': 10},
                                               'dependable_mw': power, 'maximum_mw': power+20})

    def booking(self, label, load, start, end, goal, floor, priority=90):
        return call(self.client, '/bookings', {'at': 1, 'name': label, 'load': load,
            'window': {'start': start, 'end': end}, 'goal_mw': goal, 'minimum_mw': floor, 'priority': priority})

    def contact(self, dev, tick, latched=True):
        raw = self.boards[dev].latch(1, tick, latched)
        return call(self.client, f'/devices/{dev}/frames', {'at': tick, 'raw': raw})

    def poll(self, dev, tick, boot=1):
        return call(self.client, f'/devices/{dev}/poll', {'at': tick, 'boot': boot})

    def claim(self, now=4):
        self.contact('tags', now)
        readings(self.client, self.sources['sun'], now, 320)
        result = self.poll('tags', now)
        self.assertEqual(len(result['offers']), 1)
        return result['offers'][0]

    def commands(self):
        return call(self.client, '/plans/morning/commands')

    def draft(self, name='proposal', start=4, end=10):
        return call(self.client, '/plans', {'at': 1, 'name': name, 'window': {'start': start, 'end': end}})


class PlanningTests(Fixture):
    def test_low_forecast_protects_both_appointments_before_awarding_goal(self):
        self.forecast('low', 190)
        self.booking('tour', 'outline', 4, 10, 200, 120)
        self.booking('flash', 'sparkle', 5, 8, 150, 50, priority=40)
        view = self.draft()
        self.assertTrue(view['feasible'])
        main = [item for item in view['claims'] if item['load'] == 'outline']
        flash = [item for item in view['claims'] if item['load'] == 'sparkle']
        self.assertTrue(any(item['power_mw'] == 140 for item in main))
        self.assertEqual(flash[0]['power_mw'], 50)
        self.assertEqual(flash[0]['window'], {'start': 5, 'end': 8})

    def test_infeasible_pulse_reports_missing_recovery(self):
        self.forecast('low', 400)
        self.booking('flash1', 'sparkle', 4, 6, 120, 50)
        self.booking('flash2', 'sparkle', 7, 9, 120, 50)
        result = self.draft()
        self.assertFalse(result['feasible'])
        self.assertIn('rest-unavailable', [row['reason'] for row in result['failures']])
        self.assertEqual(result['claims'], [])
        self.check_error('/plans/proposal/release', {'at': 2}, 'plan-infeasible')

    def test_freeze_keeps_input_and_detects_new_forecast_covering_old_scope(self):
        self.forecast('base', 240)
        self.booking('tour', 'outline', 4, 10, 200, 120)
        first = self.draft()
        self.forecast('revised', 180)
        self.check_error('/plans/proposal/release', {'at': 2}, 'plan-stale')
        same = call(self.client, '/plans/proposal')
        self.assertEqual(same['input_sha256'], first['input_sha256'])
        second = self.draft('revised')
        self.assertNotEqual(second['input_sha256'], first['input_sha256'])
        self.assertEqual(second['claims'][0]['power_mw'], 180)

    def test_draft_rejects_window_that_cuts_appointment(self):
        self.forecast('base', 240)
        self.booking('tour', 'outline', 4, 10, 200, 120)
        fields = {'at': 1, 'name': 'partial', 'window': {'start': 5, 'end': 9}}
        self.check_error('/plans', fields, 'partial-booking-window')

    def test_only_one_released_plan_can_own_the_bus(self):
        self.forecast('base', 300)
        self.booking('tour', 'outline', 4, 10, 200, 120)
        self.draft('a')
        self.draft('b')
        first = call(self.client, '/plans/a/release', {'at': 2})
        again = call(self.client, '/plans/a/release', {'at': 2})
        self.assertEqual(first, again)
        self.check_error('/plans/b/release', {'at': 2}, 'plan-overlap')
        self.assertEqual(len(call(self.client, '/plans/a/commands')), 1)
        self.assertEqual(call(self.client, '/plans/b/commands'), [])

    def test_boot_change_invalidates_frozen_controller_even_with_same_configuration(self):
        self.forecast('base', 300)
        self.booking('tour', 'outline', 4, 10, 200, 120)
        self.draft()
        self.boards['tags'].restart(2, 2)
        call(self.client, '/devices/tags/boots', self.sources['tags'].anchor())
        self.check_error('/plans/proposal/release', {'at': 2}, 'plan-stale')

    def test_repeat_booking_keeps_original_and_overlap_is_rejected(self):
        original = self.booking('tour', 'outline', 4, 10, 200, 120)
        repeat = self.booking('tour', 'outline', 4, 10, 200, 120)
        self.assertTrue(original['created'])
        self.assertFalse(repeat['created'])
        fields = {'at': 1, 'name': 'other', 'load': 'outline', 'window': {'start': 8, 'end': 11},
                  'goal_mw': 200, 'minimum_mw': 120, 'priority': 10}
        self.check_error('/bookings', fields, 'booking-overlap')

    def test_meter_port_has_only_one_owner(self):
        fields = {'at': 1, 'device': 'witness', 'port': 1, 'load': 'sparkle'}
        self.check_error('/meters', fields, 'meter-in-use')
        fields['load'] = 'outline'
        unchanged = call(self.client, '/meters', fields)
        self.assertFalse(unchanged['created'])
        self.assertEqual(unchanged['attached_at'], 0)


class ExecutionTests(Fixture):
    def setUp(self):
        super().setUp()
        book_show(self.client)

    def test_offer_is_visible_without_adoption_until_matching_wire_arrives(self):
        offer = self.claim()
        entry = call(self.client, '/agenda', params={'start': 4, 'end': 10})['bookings'][0]
        self.assertEqual(entry['progress'], 'awaiting-physical-proof')
        record = call(self.client, '/bookings/tour/report')
        self.assertEqual(record['adoption']['confirmed'], [])
        decision, = self.boards['tags'].step(4, [offer], 310)
        accepted = call(self.client, '/devices/tags/frames', {'at': 4, 'raw': decision.raw})
        repeated = call(self.client, '/devices/tags/frames', {'at': 4, 'raw': decision.raw})
        self.assertTrue(repeated['duplicate'])
        self.assertEqual(repeated['id'], accepted['id'])
        self.assertEqual(self.commands()[0]['applied_event'], accepted['id'])
        entry = call(self.client, '/agenda', params={'start': 4, 'end': 10})['bookings'][0]
        self.assertEqual(entry['progress'], 'adopted')

    def test_unissued_wrong_power_and_right_receipt_have_distinct_outcomes(self):
        queued = self.commands()[0]
        self.assertEqual(queued['state'], 'queued')
        board = self.sources['tags']
        core = {'command': queued['command'], 'port': 1, 'mount': 22, 'mw': 200}
        unissued = board.frame(Kind.APPLIED, 4, core)
        accepted = call(self.client, '/devices/tags/frames', {'at': 4, 'raw': unissued})
        self.assertEqual(accepted['outcome'], 'apply-without-offer')
        self.claim()
        mismatch = board.frame(Kind.APPLIED, 4, dict(core, mw=121))
        bad = call(self.client, '/devices/tags/frames', {'at': 4, 'raw': mismatch})
        self.assertEqual(bad['outcome'], 'apply-identity-mismatch')
        good = board.frame(Kind.APPLIED, 4, core)
        hit = call(self.client, '/devices/tags/frames', {'at': 4, 'raw': good})
        self.assertEqual(hit['outcome'], 'apply-confirmed')
        another = board.frame(Kind.APPLIED, 4, core)
        duplicate = call(self.client, '/devices/tags/frames', {'at': 4, 'raw': another})
        self.assertFalse(duplicate['duplicate'])
        self.assertEqual(duplicate['outcome'], 'apply-already-proven')
        self.assertEqual(self.commands()[0]['applied_event'], hit['id'])

    def test_open_contact_prevents_offer_even_with_verified_supply(self):
        readings(self.client, self.sources['sun'], 4, 320)
        self.contact('tags', 4, False)
        not_offered = self.poll('tags', 4)
        self.assertEqual(not_offered['offers'], [])
        self.assertEqual(not_offered['withheld'][0]['reason'], 'no-confirmed-contact')
        self.assertEqual(not_offered['supply']['range_mw'][0], 310)

    def test_reboot_invalidates_pending_offer_and_keeps_old_frame(self):
        offer = self.claim()
        proof, = self.boards['tags'].step(4, [offer], 310)
        self.boards['tags'].restart(2, 5)
        call(self.client, '/devices/tags/boots', self.sources['tags'].anchor())
        response = call(self.client, '/devices/tags/frames', {'at': 5, 'raw': proof.raw})
        self.assertEqual(response['outcome'], 'apply-historical-boot')
        self.assertEqual(self.poll('tags', 5, 2)['offers'], [])
        self.assertEqual(self.commands()[0]['state'], 'expired')
        self.assertEqual(self.commands()[0]['reason'], 'boot-changed')
        self.assertEqual(call(self.client, f'/frames/{response["id"]}')['raw'], proof.raw)

    def test_sealed_plan_leaves_old_offer_but_will_not_adopt_late_receipt(self):
        offer = self.claim()
        raw, = self.boards['tags'].step(4, [offer], 310)
        closed = call(self.client, '/plans/morning/close', {'at': 5})
        self.assertEqual(closed['state'], 'closed')
        outcome = call(self.client, '/devices/tags/frames', {'at': 5, 'raw': raw.raw})
        self.assertEqual(outcome['outcome'], 'apply-without-offer')
        self.assertEqual(self.commands()[0]['state'], 'canceled')
        self.assertEqual(self.commands()[0]['reason'], 'plan-closed')

    def test_bundle_rollback_keeps_clock_and_original_identity(self):
        raw = self.sources['sun'].measure(Kind.SUPPLY, 0, 5, 320)
        frames = [{'at': 5, 'device': 'sun', 'raw': raw},
                  {'at': 6, 'device': 'sun', 'raw': packed(b'invalid')}]
        self.check_error('/frames/bundle', {'frames': frames}, 'bad-size', 422)
        status = call(self.client, '/status')
        self.assertEqual(status['at'], 2)
        self.assertEqual(status['records']['events'], 4)
        response = call(self.client, '/frames/bundle', {'frames': frames[:1]})
        self.assertEqual(response['created'], 1)
        self.assertEqual(response['events'][0]['id'], 5)

    def test_reordered_clock_and_strict_types_do_not_mutate(self):
        self.check_error('/clock', {'at': 1}, 'clock-backwards')
        invalid = self.client.post('/clock', json={'at': '3'})
        extra = self.client.post('/clock', json={'at': 3, 'client': 'extra'})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(extra.status_code, 422)
        self.assertEqual(call(self.client, '/status')['at'], 2)

    def test_independent_measurement_gap_is_not_inferred_from_application(self):
        offer = self.claim()
        decision, = self.boards['tags'].step(4, [offer], 310)
        call(self.client, '/devices/tags/frames', {'at': 4, 'raw': decision.raw})
        draw = self.boards['tags'].draw(1, 4)
        call(self.client, '/devices/tags/frames', {'at': 4, 'raw': draw})
        call(self.client, '/clock', {'at': 10})
        check = call(self.client, '/bookings/tour/review')
        self.assertEqual(check['categories']['proof-without-meter']['ranges'], [[4, 10]])
        self.check_error('/handoffs', {'at': 10, 'name': 'draft', 'destination': 'north',
                          'booking': 'tour'}, 'settlement-pending')

    def test_historical_report_uses_receipt_and_sampling_cutoff(self):
        self.claim()
        scope = {'known_at': 3, 'start': 4, 'end': 6}
        early = call(self.client, '/bookings/tour/report', params=scope)
        self.assertEqual(early['measurement']['missing'], [[4, 6]])
        self.assertEqual(early['adoption']['unknown'], [[4, 6]])
        response = self.client.get('/bookings/tour/report', params=dict(scope, known_at=9))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['code'], 'unknown-clock')


class HandoffTests(Fixture):
    def completed(self):
        book_show(self.client)
        live, track = withhold_then_run(self.client, self.sources, self.boards, self.path)
        self.addCleanup(live.close)
        self.client = live
        return finish_show(live), track

    def test_end_to_end_recovery_and_live_budget_conflict(self):
        result, track = self.completed()
        rejected = [row for row in track if row['device'] == 'strip' and row['at'] == 5][0]
        recovered = [row for row in track if row['device'] == 'strip' and row['at'] == 6][0]
        self.assertEqual(rejected['gate'][0]['reason'], 'live-power-shortfall')
        self.assertEqual(rejected['power_mw'], 0)
        self.assertEqual(recovered['power_mw'], 110)
        self.assertEqual(result['report']['measurement']['observed_energy_mj'], [1200, 1200])
        self.assertEqual(result['receipt']['state'], 'received')
        self.assertEqual(result['checked']['events_verified'], 7)

    def test_wrong_receiver_and_content_are_rejected_and_retry_idempotent(self):
        result, _ = self.completed()
        receipt = result['receipt']
        wrong = self.client.get('/handoffs/tour-office', params={'destination': 'elsewhere'})
        self.assertEqual(wrong.status_code, 403)
        self.check_error('/handoffs/tour-office/receipt', {'at': 12, 'destination': 'elsewhere',
                          'manifest_sha256': receipt['manifest_sha256']}, 'handoff-destination', 403)
        self.check_error('/handoffs/tour-office/receipt', {'at': 12, 'destination': 'class-office',
                          'manifest_sha256': '0'*64}, 'handoff-digest')
        retry = call(self.client, '/handoffs/tour-office/receipt', {'at': 12, 'destination': 'class-office',
                     'manifest_sha256': receipt['manifest_sha256']})
        self.assertEqual(retry['received_at'], 11)

    def test_overlapping_subscope_has_separate_recipient_and_source_index(self):
        whole, _ = self.completed()
        other = call(self.client, '/handoffs', {'at': 12, 'name': 'sample', 'destination': 'east',
                     'booking': 'tour', 'window': {'start': 5, 'end': 6}})
        self.assertNotEqual(whole['receipt']['manifest_sha256'], other['manifest_sha256'])
        inbox = call(self.client, '/handoffs', params={'destination': 'east'})
        self.assertEqual([row['name'] for row in inbox], ['sample'])
        self.assertIsNone(inbox[0]['received_at'])
        res = self.client.get('/handoffs/sample/frames/1', params={'destination': 'east'})
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.json()['code'], 'event-out-of-scope')

    def test_offline_verify_rejects_tampered_or_missing_raw_record(self):
        result, _ = self.completed()
        handoff = result['package']['handoff']
        frames = result['package']['frames']
        checksum = result['receipt']['manifest_sha256']
        from lumen.model import DomainError
        with self.assertRaises(DomainError):
            inspect_package(handoff, frames[:-1], 'class-office', checksum)
        changed = [dict(frames[0], raw=packed(b'not the original')), *frames[1:]]
        with self.assertRaises(DomainError):
            inspect_package(handoff, changed, 'class-office', checksum)

    def test_exercise_refuses_to_overwrite_populated_database(self):
        before = call(self.client, '/status')
        with self.assertRaisesRegex(RuntimeError, '空白数据库'):
            run_exercise(self.path)
        self.assertEqual(call(self.client, '/status'), before)
