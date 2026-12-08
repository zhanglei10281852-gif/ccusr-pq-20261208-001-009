
from dataclasses import replace
import unittest

from lumen.board import Board, FrameSource, Outbox
from lumen.inventory import Device
from lumen.model import DomainError, Kind, Load, LoadStyle
from lumen.wire import decode, from_b64


class BoardTests(unittest.TestCase):
    def setUp(self):
        device = Device('ctrl', 'Z9', 20, 1, 'controller', 21, (1,), 2, 5)
        self.source = FrameSource(device, 1, 0, 65534, 65534)
        self.profile = Load('flash', 'ctrl', 1, LoadStyle.PULSE, 50, 200, 160, 3, 2)
        self.board = Board(self.source, [self.profile])
        self.board.latch(1, 0, True)

    def offer(self, number, start, end, power, **override):
        result = {'command': number, 'device': 'ctrl', 'boot': 1,
                  'mount': 21, 'port': 1, 'window': [start, end],
                  'mw': power, 'state': 'offered'}
        result.update(override)
        return result

    def test_local_ceiling_can_refuse_service_offer(self):
        declined, = self.board.step(1, [self.offer(1, 1, 4, 100)], 95)
        self.assertEqual(declined.reason, 'bus-limit')
        self.assertEqual(declined.power_mw, 0)
        self.assertIsNone(declined.raw)
        adopted, = self.board.step(2, [self.offer(1, 1, 4, 100)], 110)
        self.assertEqual(adopted.power_mw, 100)
        echo = decode(from_b64(adopted.raw), 'ctrl', 20, (1,))
        self.assertEqual(echo.kind, Kind.APPLIED)
        self.assertEqual(echo.tick, 0)
        self.assertEqual(echo.data['command'], 1)

    def test_interlock_holds_witness_separate_from_power(self):
        first, = self.board.step(1, [self.offer(1, 1, 5, 100)], 160)
        self.assertEqual(first.reason, 'adopted')
        self.board.latch(1, 2, False)
        rejected, = self.board.step(2, [self.offer(1, 1, 5, 100)], 160)
        self.assertEqual(rejected.reason, 'latch-open')
        self.assertEqual(rejected.power_mw, 0)
        self.board.latch(1, 3, True)
        recovery, = self.board.step(3, [self.offer(2, 3, 6, 100)], 160)
        self.assertEqual(recovery.reason, 'recovery-time')
        works, = self.board.step(4, [self.offer(2, 3, 6, 100)], 160)
        self.assertEqual(works.reason, 'adopted')

    def test_fails_closed_when_clock_steps_are_missing(self):
        active, = self.board.step(1, [self.offer(1, 1, 5, 100)], 160)
        self.assertEqual(active.power_mw, 100)
        gap, = self.board.step(4, [], 160)
        self.assertEqual(gap.power_mw, 0)
        replay, = self.board.step(5, [self.offer(1, 1, 6, 100)], 160)
        self.assertEqual(replay.reason, 'terminal-lease')
        self.assertIsNone(replay.raw)

    def test_cannot_adopt_wrong_boot_after_restart(self):
        self.board.restart(2, 1)
        with self.assertRaisesRegex(DomainError, '启动身份'):
            self.board.step(1, [self.offer(1, 1, 5, 100)], 140)
        self.board.latch(1, 1, True)
        current, = self.board.step(1, [self.offer(2, 1, 5, 100, boot=2)], 140)
        self.assertEqual(current.reason, 'adopted')
        packet = decode(from_b64(current.raw), 'ctrl', 20, (1,))
        self.assertEqual(packet.boot, 2)

    def test_local_runtime_limit_blocks_continuous_hold(self):
        self.board.step(1, [self.offer(1, 1, 7, 100)], 140)
        self.board.step(2, [], 140)
        three, = self.board.step(3, [], 140)
        self.assertEqual(three.power_mw, 100)
        four, = self.board.step(4, [], 140)
        self.assertEqual(four.power_mw, 0)
        draw = self.board.draw(1, 4, 3)
        self.assertEqual(decode(from_b64(draw), 'ctrl', 20, (1,)).data['mw'], 0)

    def test_board_rejects_duplicate_channel_and_unconfigured_device(self):
        with self.assertRaises(DomainError):
            Board(self.source, [self.profile, replace(self.profile, name='duplicate')])
        with self.assertRaises(DomainError):
            Board(self.source, [replace(self.profile, device='other')])

    def test_outbox_keeps_pending_on_incomplete_receipt(self):
        out = Outbox()
        out.route('ctrl', self.source.hello(0), 4)
        out.route('ctrl', self.source.hello(1), 6)
        with self.assertRaises(DomainError):
            out.confirm(4, {'events': []})
        self.assertEqual([item['at'] for item in out.ready(9)], [4, 6])
        out.confirm(4, {'events': [{'id': 12}]})
        self.assertEqual([item['at'] for item in out.ready(9)], [6])
