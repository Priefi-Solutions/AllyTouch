"""Tests for the routing logic, without hardware. Run: python3 -m unittest -v"""

import unittest

from evdev import ecodes as e

import ally_touchpad as at

REGION = (1320, 480, 1920, 1080)  # default: 50x50 mm, bottom right, 1920x1080 @ 12/mm


class StateSink:
    """Interprets what a Target writes, like the kernel would."""

    def __init__(self):
        self.slot = 0
        self.slots = {}  # slot -> {"tid", "x", "y"}
        self.keys = {}
        self.abs = {}
        self.frames = 0

    def write(self, etype, code, value):
        if etype == e.EV_KEY:
            self.keys[code] = value
        elif code == e.ABS_MT_SLOT:
            self.slot = value
        elif code == e.ABS_MT_TRACKING_ID:
            if value < 0:
                self.slots.pop(self.slot, None)
            else:
                self.slots[self.slot] = {"tid": value, "x": None, "y": None}
        elif code == e.ABS_MT_POSITION_X:
            self.slots[self.slot]["x"] = value
        elif code == e.ABS_MT_POSITION_Y:
            self.slots[self.slot]["y"] = value
        else:
            self.abs[code] = value

    def syn(self):
        self.frames += 1

    def points(self):
        return sorted((s["x"], s["y"]) for s in self.slots.values())


class Touchscreen:
    """Generates protocol-B events like the NVTK touchscreen, with kernel dedup."""

    def __init__(self, router):
        self.router = router
        self.slot = 0
        self.last = {}
        self.now = 0.0
        self.next_tid = 100

    def _w(self, code, value):
        self.router.feed(e.EV_ABS, code, value, self.now)

    def _select(self, slot):
        if slot != self.slot:
            self.slot = slot
            self._w(e.ABS_MT_SLOT, slot)

    def _pos(self, slot, x, y):
        lx, ly = self.last.get(slot, (None, None))
        if x != lx:
            self._w(e.ABS_MT_POSITION_X, x)
        if y != ly:
            self._w(e.ABS_MT_POSITION_Y, y)
        self.last[slot] = (x, y)

    def down(self, slot, x, y):
        self._select(slot)
        self._w(e.ABS_MT_TRACKING_ID, self.next_tid)
        self.next_tid += 1
        self._pos(slot, x, y)

    def move(self, slot, x, y):
        self._select(slot)
        self._pos(slot, x, y)

    def up(self, slot):
        self._select(slot)
        self._w(e.ABS_MT_TRACKING_ID, -1)

    def syn(self, dt=0.01):
        self.now += dt
        self.router.feed(e.EV_SYN, e.SYN_REPORT, 0, self.now)


def setup(enabled=True):
    screen, pad = StateSink(), StateSink()
    toggles = []
    router = at.Router(REGION, at.Target(screen, 10, False), at.Target(pad, at.PAD_SLOTS, True),
                       toggle_max_move=60, enabled=enabled, on_toggle=toggles.append)
    return Touchscreen(router), router, screen, pad, toggles


class RoutingTest(unittest.TestCase):
    def test_touch_outside_region_goes_to_screen(self):
        ts, _, screen, pad, _ = setup()
        ts.down(0, 300, 200)
        ts.syn()
        self.assertEqual(screen.points(), [(300, 200)])
        self.assertEqual(screen.keys[e.BTN_TOUCH], 1)
        self.assertEqual(pad.points(), [])
        ts.up(0)
        ts.syn()
        self.assertEqual(screen.points(), [])
        self.assertEqual(screen.keys[e.BTN_TOUCH], 0)

    def test_touch_in_region_goes_to_pad_with_local_coordinates(self):
        ts, _, screen, pad, _ = setup()
        ts.down(0, 1500, 800)
        ts.syn()
        self.assertEqual(pad.points(), [(1500 - 1320, 800 - 480)])
        self.assertEqual(pad.keys[e.BTN_TOOL_FINGER], 1)
        self.assertEqual(screen.points(), [])

    def test_two_fingers_on_pad_report_doubletap(self):
        ts, _, _, pad, _ = setup()
        ts.down(0, 1500, 800)
        ts.down(1, 1600, 800)
        ts.syn()
        self.assertEqual(pad.keys[e.BTN_TOOL_FINGER], 0)
        self.assertEqual(pad.keys[e.BTN_TOOL_DOUBLETAP], 1)
        ts.up(1)
        ts.syn()
        self.assertEqual(pad.keys[e.BTN_TOOL_FINGER], 1)
        self.assertEqual(pad.keys[e.BTN_TOOL_DOUBLETAP], 0)

    def test_finger_keeps_its_device_and_is_clamped(self):
        ts, _, screen, pad, _ = setup()
        ts.down(0, 1400, 600)
        ts.syn()
        ts.move(0, 100, 100)  # drags far out of the region
        ts.syn()
        self.assertEqual(pad.points(), [(0, 0)])
        self.assertEqual(screen.points(), [])

    def test_mixed_fingers(self):
        ts, _, screen, pad, _ = setup()
        ts.down(0, 1500, 800)
        ts.down(1, 300, 200)
        ts.syn()
        self.assertEqual(pad.points(), [(180, 320)])
        self.assertEqual(screen.points(), [(300, 200)])

    def test_disabled_sends_everything_to_screen(self):
        ts, _, screen, pad, _ = setup(enabled=False)
        ts.down(0, 1500, 800)
        ts.syn()
        self.assertEqual(screen.points(), [(1500, 800)])
        self.assertEqual(pad.points(), [])

    def test_new_contact_without_position_uses_last_slot_position(self):
        ts, _, screen, pad, _ = setup()
        ts.down(0, 1500, 800)
        ts.syn()
        ts.up(0)
        ts.syn()
        ts.down(0, 1500, 800)  # kernel sends no position events: unchanged
        ts.syn()
        self.assertEqual(pad.points(), [(180, 320)])

    def test_syn_dropped_resets(self):
        ts, router, screen, pad, _ = setup()
        ts.down(0, 300, 200)
        ts.syn()
        router.feed(e.EV_SYN, e.SYN_DROPPED, 0, ts.now)
        ts.move(0, 310, 210)
        ts.syn()
        self.assertEqual(screen.points(), [])
        ts.down(1, 400, 400)
        ts.syn()
        self.assertEqual(screen.points(), [(400, 400)])


class ToggleTest(unittest.TestCase):
    def hold_three(self, ts, seconds):
        ts.down(0, 300, 300)
        ts.down(1, 500, 300)
        ts.down(2, 700, 300)
        ts.syn()
        ts.syn(dt=seconds)

    def lift_three(self, ts):
        for s in range(3):
            ts.up(s)
        ts.syn()

    def test_three_finger_hold_toggles_and_releases(self):
        ts, router, screen, pad, toggles = setup()
        self.hold_three(ts, at.TOGGLE_HOLD_S)
        self.assertEqual(toggles, [False])
        self.assertFalse(router.enabled)
        self.assertEqual(screen.points(), [])  # gesture fingers were released
        ts.move(0, 310, 300)
        ts.syn()
        self.assertEqual(screen.points(), [])  # and stay ignored until lifted
        self.lift_three(ts)
        self.hold_three(ts, at.TOGGLE_HOLD_S)
        self.assertEqual(toggles, [False, True])

    def test_tick_fires_without_new_events(self):
        ts, router, _, _, toggles = setup()
        self.hold_three(ts, 0.1)
        router.tick(ts.now + at.TOGGLE_HOLD_S)
        self.assertEqual(toggles, [False])

    def test_short_hold_does_nothing(self):
        ts, _, _, _, toggles = setup()
        self.hold_three(ts, 0.2)
        self.lift_three(ts)
        self.assertEqual(toggles, [])

    def test_moving_fingers_do_not_toggle(self):
        ts, _, _, _, toggles = setup()
        self.hold_three(ts, 0.1)
        ts.move(0, 500, 500)
        ts.syn(dt=at.TOGGLE_HOLD_S)
        self.assertEqual(toggles, [])

    def test_only_one_toggle_per_hold(self):
        ts, router, _, _, toggles = setup()
        self.hold_three(ts, at.TOGGLE_HOLD_S)
        router.tick(ts.now + 5)
        ts.syn(dt=5)
        self.assertEqual(toggles, [False])


class FakeGamepads:
    def __init__(self):
        self.held = set()

    def is_held(self, codes):
        return codes <= self.held


class ComboTest(unittest.TestCase):
    COMBO = (e.BTN_SELECT, e.BTN_TR)

    def test_press_fires_once_per_press(self):
        pads = FakeGamepads()
        c = at.Combo(pads, self.COMBO)
        pads.held = {e.BTN_SELECT}
        self.assertFalse(c.update(0.0))  # only one of the two buttons
        pads.held = {e.BTN_SELECT, e.BTN_TR}
        self.assertTrue(c.update(0.1))
        self.assertFalse(c.update(0.2))  # still held: no second toggle
        self.assertFalse(c.update(5.0))
        pads.held = {e.BTN_SELECT}
        self.assertFalse(c.update(5.1))
        pads.held = {e.BTN_SELECT, e.BTN_TR}
        self.assertTrue(c.update(5.2))  # pressed again

    def test_hold_needs_the_hold_time(self):
        pads = FakeGamepads()
        c = at.Combo(pads, self.COMBO, hold_s=1.0)
        pads.held = set(self.COMBO)
        self.assertFalse(c.update(0.0))
        self.assertFalse(c.update(0.9))
        self.assertFalse(c.active)
        self.assertTrue(c.update(1.0))
        self.assertTrue(c.active)
        self.assertFalse(c.update(3.0))

    def test_short_hold_does_nothing(self):
        pads = FakeGamepads()
        c = at.Combo(pads, self.COMBO, hold_s=1.0)
        pads.held = set(self.COMBO)
        c.update(0.0)
        pads.held = set()
        self.assertFalse(c.update(0.5))
        pads.held = set(self.COMBO)
        self.assertFalse(c.update(0.6))  # timer starts again
        self.assertFalse(c.update(1.5))
        self.assertTrue(c.update(1.6))

    def test_active_follows_the_buttons(self):
        pads = FakeGamepads()
        c = at.Combo(pads, self.COMBO)
        pads.held = set(self.COMBO)
        c.update(0.0)
        self.assertTrue(c.active)
        pads.held = set()
        c.update(0.1)
        self.assertFalse(c.active)

    def test_empty_combo_never_fires(self):
        pads = FakeGamepads()
        c = at.Combo(pads, ())
        self.assertFalse(c.update(0.0))
        self.assertFalse(c.active)


class Event:
    def __init__(self, etype, code, value):
        self.type, self.code, self.value = etype, code, value


class FakeDevice:
    path = "/dev/input/event99"
    name = "fake pad"

    def __init__(self):
        self.queue = []

    def read(self):
        events, self.queue = self.queue, []
        return events

    def close(self):
        pass


class TriggerTest(unittest.TestCase):
    def watcher(self, combo):
        w = at.GamepadWatcher([combo], threshold=0.5)
        dev = FakeDevice()
        # the Ally X reports its triggers as ABS_Z / ABS_RZ from 0 to 255
        w.devices[7] = (dev, set(), {e.ABS_Z: 127.5, e.ABS_RZ: 127.5})
        return w, dev

    def feed(self, w, dev, *events):
        dev.queue = [Event(*ev) for ev in events]
        w.read(7)

    def test_parse_triggers(self):
        self.assertEqual(at.parse_combo("LT+RT"), (at.Axis(e.ABS_Z), at.Axis(e.ABS_RZ)))
        self.assertEqual(at.parse_combo("abs_z+btn_tr"), (at.Axis(e.ABS_Z), e.BTN_TR))
        with self.assertRaises(Exception):
            at.parse_combo("ABS_MT_SLOT")

    def test_trigger_counts_past_the_threshold(self):
        combo = at.parse_combo("LT+RT")
        w, dev = self.watcher(combo)
        codes = frozenset(combo)
        self.feed(w, dev, (e.EV_ABS, e.ABS_Z, 255), (e.EV_ABS, e.ABS_RZ, 100))
        self.assertFalse(w.is_held(codes))  # RT only at 100/255
        self.feed(w, dev, (e.EV_ABS, e.ABS_RZ, 200))
        self.assertTrue(w.is_held(codes))
        self.feed(w, dev, (e.EV_ABS, e.ABS_Z, 20))
        self.assertFalse(w.is_held(codes))

    def test_trigger_and_button_mixed(self):
        combo = at.parse_combo("LT+BTN_TR")
        w, dev = self.watcher(combo)
        codes = frozenset(combo)
        self.feed(w, dev, (e.EV_KEY, e.BTN_TR, 1))
        self.assertFalse(w.is_held(codes))
        self.feed(w, dev, (e.EV_ABS, e.ABS_Z, 255))
        self.assertTrue(w.is_held(codes))
        self.feed(w, dev, (e.EV_KEY, e.BTN_TR, 0))
        self.assertFalse(w.is_held(codes))

    def test_combo_press_with_triggers(self):
        combo = at.parse_combo("LT+RT")
        w, dev = self.watcher(combo)
        c = at.Combo(w, combo)
        self.feed(w, dev, (e.EV_ABS, e.ABS_Z, 255), (e.EV_ABS, e.ABS_RZ, 255))
        self.assertTrue(c.update(0.0))
        self.assertFalse(c.update(0.1))


class SwitchingTest(unittest.TestCase):
    def test_quiet_switch_does_not_notify(self):
        ts, router, screen, pad, toggles = setup(enabled=False)
        router.set_enabled(True, notify=False)
        self.assertEqual(toggles, [])
        ts.down(0, 1500, 800)
        ts.syn()
        self.assertEqual(pad.points(), [(180, 320)])

    def test_switching_off_releases_touches_on_the_pad(self):
        ts, router, screen, pad, _ = setup()
        ts.down(0, 1500, 800)
        ts.syn()
        router.set_enabled(False, notify=False)
        self.assertEqual(pad.points(), [])
        self.assertEqual(pad.keys[e.BTN_TOUCH], 0)
        ts.move(0, 1510, 800)
        ts.syn()
        self.assertEqual(screen.points(), [])  # ignored until lifted

    def test_gesture_can_be_turned_off(self):
        ts, router, _, _, toggles = setup()
        router.gesture = False
        for s in range(3):
            ts.down(s, 300 + 200 * s, 300)
        ts.syn()
        ts.syn(dt=at.TOGGLE_HOLD_S)
        router.tick(ts.now + 5)
        self.assertEqual(toggles, [])


class FakeProc:
    def __init__(self):
        self.lines = []
        self.stdin = self

    def poll(self):
        return None

    def write(self, data):
        self.lines.append(data.decode().split()[:3])

    def flush(self):
        pass


class OverlayManagerTest(unittest.TestCase):
    def manager(self, mode="combo"):
        m = at.OverlayManager(mode, (0.6875, 0.4444, 1.0, 1.0))
        m.proc = FakeProc()
        return m

    def last(self, m):
        return m.proc.lines[-1] if m.proc.lines else None

    def test_combo_shows_only_while_enabled(self):
        m = self.manager()
        m.update(0.0, True, True)
        self.assertEqual(self.last(m), ["state", "1", "1"])
        m.update(0.1, True, False)  # region switched off while holding
        self.assertEqual(self.last(m), ["state", "0", "0"])

    def test_no_frame_when_switching_off(self):
        m = self.manager()
        m.flash(0.0)
        m.update(0.0, False, False)
        self.assertNotIn(["state", "1", "0"], m.proc.lines)  # never shown
        self.assertTrue(all(line[1] == "0" for line in m.proc.lines))

    def test_flash_when_switching_on(self):
        m = self.manager()
        m.flash(0.0)
        m.update(0.0, False, True)
        self.assertEqual(self.last(m), ["state", "1", "1"])
        m.update(m.FLASH_S + 0.1, False, True)
        self.assertEqual(self.last(m), ["state", "0", "1"])

    def test_always_hides_while_off(self):
        m = self.manager("always")
        m.update(0.0, False, True)
        self.assertEqual(self.last(m), ["state", "1", "1"])
        m.update(0.1, False, False)
        self.assertEqual(self.last(m), ["state", "0", "0"])
        m.update(0.2, False, True)
        self.assertEqual(self.last(m), ["state", "1", "1"])


class RegionTest(unittest.TestCase):
    X, Y = (0, 1920, 12), (0, 1080, 12)  # the Ally X panel

    def test_default_is_50mm_bottom_right(self):
        self.assertEqual(at.compute_region(self.X, self.Y), REGION)

    def test_size_corner_margin(self):
        self.assertEqual(at.compute_region(self.X, self.Y, (60, 40), "top-left", 5),
                         (60, 60, 60 + 720, 60 + 480))
        self.assertEqual(at.compute_region(self.X, self.Y, (30, 30), "bottom-left"),
                         (0, 720, 360, 1080))

    def test_size_is_capped_at_the_screen(self):
        self.assertEqual(at.compute_region(self.X, self.Y, (500, 500)), (0, 0, 1920, 1080))

    def test_fractions(self):
        self.assertEqual(at.compute_region(self.X, self.Y, fractions=(0.5, 0.5, 1, 1)),
                         (960, 540, 1920, 1080))
        f = at.region_fractions(REGION, self.X, self.Y)
        self.assertAlmostEqual(f[0], 1320 / 1920)
        self.assertAlmostEqual(f[1], 480 / 1080)

    def test_parse_size(self):
        self.assertEqual(at.parse_size("50x40"), (50.0, 40.0))
        self.assertEqual(at.parse_size("45"), (45.0, 45.0))
        with self.assertRaises(Exception):
            at.parse_size("0x5")

    def test_parse_combo(self):
        self.assertEqual(at.parse_combo("BTN_THUMBL+BTN_THUMBR"), (e.BTN_THUMBL, e.BTN_THUMBR))
        self.assertEqual(at.parse_combo("select,tr"), (e.BTN_SELECT, e.BTN_TR))
        self.assertEqual(at.parse_combo("none"), ())
        with self.assertRaises(Exception):
            at.parse_combo("BTN_NOPE")

    def test_parse_region(self):
        self.assertEqual(at.parse_region("0.6,0.45,1,1"), (0.6, 0.45, 1.0, 1.0))
        for bad in ("1,0,0.5,1", "0,0,1", "a,b,c,d", "0,0,1.5,1"):
            with self.assertRaises(Exception):
                at.parse_region(bad)


if __name__ == "__main__":
    unittest.main()
