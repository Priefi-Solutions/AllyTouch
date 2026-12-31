#!/usr/bin/env python3
"""ally-touchpad: use a corner of the ROG Xbox Ally X touchscreen as a touchpad.

The physical touchscreen is grabbed exclusively. Every touch is routed by the
position where it started:

  * inside the region  -> a virtual libinput touchpad (pointer motion,
                          tap-to-click, two-finger scroll, ...)
  * everywhere else    -> a virtual touchscreen that behaves like the real one

Holding three fingers still on the screen for a moment toggles the touchpad
region on and off. SIGUSR1 toggles as well.

In Game Mode the region can be shown on top of the game (ally_overlay.py)
while a gamepad button combo is held, and briefly after every toggle.

Works with anything that reads input through libinput, including gamescope
(Steam Game Mode).
"""

import argparse
import errno
import glob
import logging
import os
import pwd
import select
import signal
import subprocess
import sys
import time

from evdev import AbsInfo, InputDevice, UInput, ecodes as e, list_devices

VERSION = "0.1.0"

DEFAULT_DEVICE_NAME = "NVTK0603:00 0603:F200"

SCREEN_NAME = "ally-touchpad virtual touchscreen"
PAD_NAME = "ally-touchpad virtual touchpad"
OWN_NAMES = (SCREEN_NAME, PAD_NAME)

PAD_SLOTS = 5
PAD_TOOLS = (
    e.BTN_TOOL_FINGER,
    e.BTN_TOOL_DOUBLETAP,
    e.BTN_TOOL_TRIPLETAP,
    e.BTN_TOOL_QUADTAP,
    e.BTN_TOOL_QUINTTAP,
)

TOGGLE_FINGERS = 3
TOGGLE_HOLD_S = 0.8
TOGGLE_MAX_MOVE_MM = 5.0
OVERLAY_COMBO_HOLD_S = 0.4

log = logging.getLogger("ally-touchpad")


class Target:
    """One virtual multitouch device (protocol B) fed through a sink.

    A sink is anything with write(type, code, value) and syn(), such as
    evdev.UInput.
    """

    def __init__(self, sink, nslots, is_pad):
        self.sink = sink
        self.is_pad = is_pad
        self.free = list(range(nslots))
        self.active = {}  # target slot -> (x, y)
        self.next_tid = 1
        self.dirty = False

    def down(self, x, y):
        if not self.free:
            return None
        ts = self.free.pop(0)
        tid = self.next_tid
        self.next_tid = self.next_tid % 65535 + 1
        w = self.sink.write
        w(e.EV_ABS, e.ABS_MT_SLOT, ts)
        w(e.EV_ABS, e.ABS_MT_TRACKING_ID, tid)
        w(e.EV_ABS, e.ABS_MT_POSITION_X, x)
        w(e.EV_ABS, e.ABS_MT_POSITION_Y, y)
        self.active[ts] = (x, y)
        self.dirty = True
        return ts

    def move(self, ts, x, y):
        if self.active.get(ts) == (x, y):
            return
        w = self.sink.write
        w(e.EV_ABS, e.ABS_MT_SLOT, ts)
        w(e.EV_ABS, e.ABS_MT_POSITION_X, x)
        w(e.EV_ABS, e.ABS_MT_POSITION_Y, y)
        self.active[ts] = (x, y)
        self.dirty = True

    def up(self, ts):
        if ts not in self.active:
            return
        w = self.sink.write
        w(e.EV_ABS, e.ABS_MT_SLOT, ts)
        w(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
        del self.active[ts]
        self.free.append(ts)
        self.free.sort()
        self.dirty = True

    def commit(self):
        if not self.dirty:
            return
        w = self.sink.write
        n = len(self.active)
        w(e.EV_KEY, e.BTN_TOUCH, 1 if n else 0)
        if self.is_pad:
            for count, code in enumerate(PAD_TOOLS, start=1):
                w(e.EV_KEY, code, 1 if n == count else 0)
        if n:
            x, y = self.active[min(self.active)]
            w(e.EV_ABS, e.ABS_X, x)
            w(e.EV_ABS, e.ABS_Y, y)
        self.sink.syn()
        self.dirty = False

    def release_all(self):
        for ts in list(self.active):
            self.up(ts)
        self.commit()


class Contact:
    __slots__ = ("x", "y", "new", "moved", "target", "tslot", "gx", "gy")

    def __init__(self, x, y):
        self.x = x
        self.y = y
        self.new = True
        self.moved = False
        self.target = None
        self.tslot = None
        self.gx = None
        self.gy = None


class Router:
    """Splits the touches of one source touchscreen between two targets."""

    def __init__(self, region, screen, pad, toggle_max_move,
                 enabled=True, on_toggle=None, gesture=True):
        self.rx0, self.ry0, self.rx1, self.ry1 = region
        self.screen = screen
        self.pad = pad
        self.enabled = enabled
        self.on_toggle = on_toggle
        self.gesture = gesture
        self.toggle_max_move = toggle_max_move
        self.reset_source(0)

    # -- source state -----------------------------------------------------

    def reset_source(self, current_slot):
        """Forget all source contacts, e.g. after (re)opening the device."""
        self.slot = current_slot
        self.contacts = {}  # source slot -> Contact
        self.last_pos = {}  # source slot -> [x, y]; survives the contact
        self.ended = []
        self.dropped = False
        self.armed = True
        self.g_start = None
        self.screen.release_all()
        self.pad.release_all()

    def feed(self, etype, code, value, now):
        if etype == e.EV_SYN:
            if code == e.SYN_DROPPED:
                self.dropped = True
            elif code == e.SYN_REPORT:
                if self.dropped:
                    log.warning("events dropped, resetting touch state")
                    self.reset_source(self.slot)
                else:
                    self._flush(now)
            return
        if self.dropped or etype != e.EV_ABS:
            return

        if code == e.ABS_MT_SLOT:
            self.slot = value
        elif code == e.ABS_MT_TRACKING_ID:
            old = self.contacts.pop(self.slot, None)
            if old is not None:
                self.ended.append(old)
            if value >= 0:
                # The kernel drops values that did not change since the last
                # contact in this slot, so start from the slot's last position.
                pos = self.last_pos.setdefault(self.slot, [0, 0])
                self.contacts[self.slot] = Contact(pos[0], pos[1])
        elif code in (e.ABS_MT_POSITION_X, e.ABS_MT_POSITION_Y):
            axis = 0 if code == e.ABS_MT_POSITION_X else 1
            self.last_pos.setdefault(self.slot, [0, 0])[axis] = value
            c = self.contacts.get(self.slot)
            if c is not None:
                if axis == 0:
                    c.x = value
                else:
                    c.y = value
                c.moved = True

    # -- routing ----------------------------------------------------------

    def in_region(self, x, y):
        return self.rx0 <= x <= self.rx1 and self.ry0 <= y <= self.ry1

    def _map(self, c):
        if c.target is self.pad:
            return (min(max(c.x - self.rx0, 0), self.rx1 - self.rx0),
                    min(max(c.y - self.ry0, 0), self.ry1 - self.ry0))
        return c.x, c.y

    def _release(self, c):
        if c.target is not None:
            c.target.up(c.tslot)
            c.target = None

    def _flush(self, now):
        for c in self.ended:
            self._release(c)
        self.ended.clear()

        for c in self.contacts.values():
            if c.new:
                c.new = False
                target = self.pad if (self.enabled and self.in_region(c.x, c.y)) \
                    else self.screen
                c.target = target
                c.tslot = target.down(*self._map(c))
                if c.tslot is None:
                    c.target = None
            elif c.moved and c.target is not None:
                c.target.move(c.tslot, *self._map(c))
            c.moved = False

        self.screen.commit()
        self.pad.commit()
        if self.gesture:
            self._gesture(now)

    # -- toggle gesture ---------------------------------------------------

    def _gesture(self, now):
        active = list(self.contacts.values())
        if not active:
            self.armed = True
            self.g_start = None
            return
        if not self.armed:
            return
        if len(active) < TOGGLE_FINGERS:
            self.g_start = None
            return
        if self.g_start is None:
            self.g_start = now
            for c in active:
                c.gx, c.gy = c.x, c.y
            return
        lim = self.toggle_max_move
        for c in active:
            if c.gx is None:
                c.gx, c.gy = c.x, c.y
            elif abs(c.x - c.gx) > lim or abs(c.y - c.gy) > lim:
                self.g_start = None
                self.armed = False  # moving fingers: no toggle until all lift
                return
        self.tick(now)

    def tick(self, now):
        """Call regularly; fires the toggle once the fingers were held long enough."""
        if self.g_start is not None and now - self.g_start >= TOGGLE_HOLD_S:
            self.g_start = None
            self.armed = False
            self.set_enabled(not self.enabled)

    def set_enabled(self, enabled, notify=True):
        self.enabled = enabled
        # Touches that are down right now are ignored until they lift, so
        # nothing jumps between the two devices mid-gesture.
        for c in self.contacts.values():
            self._release(c)
            c.new = False
        self.screen.commit()
        self.pad.commit()
        log.log(logging.INFO if notify else logging.DEBUG,
                "touchpad region %s", "ON" if enabled else "OFF")
        if notify and self.on_toggle:
            self.on_toggle(enabled)


# -- dry run ----------------------------------------------------------------


class LogSink:
    """A sink that logs touch down and up instead of creating a device."""

    def __init__(self, label):
        self.label = label
        self.slot = 0
        self.slots = {}
        self.before = set()

    def write(self, etype, code, value):
        if etype != e.EV_ABS:
            return
        if code == e.ABS_MT_SLOT:
            self.slot = value
        elif code == e.ABS_MT_TRACKING_ID:
            if value < 0:
                self.slots.pop(self.slot, None)
            else:
                self.slots[self.slot] = [0, 0]
        elif code == e.ABS_MT_POSITION_X and self.slot in self.slots:
            self.slots[self.slot][0] = value
        elif code == e.ABS_MT_POSITION_Y and self.slot in self.slots:
            self.slots[self.slot][1] = value

    def syn(self):
        now = set(self.slots)
        for s in sorted(now - self.before):
            x, y = self.slots[s]
            log.info("%s: finger down at %d,%d", self.label, x, y)
        for s in sorted(self.before - now):
            log.info("%s: finger up", self.label)
        self.before = now


# -- devices ----------------------------------------------------------------


def find_device(args):
    if args.device:
        path = args.device if args.device.startswith("/") else "/dev/input/" + args.device
        try:
            return InputDevice(path)
        except OSError as ex:
            log.debug("cannot open %s: %s", path, ex)
            return None
    for path in list_devices():
        try:
            dev = InputDevice(path)
        except OSError:
            continue
        if dev.name == args.device_name and dev.name not in OWN_NAMES:
            return dev
        dev.close()
    return None


def axis(dev, code):
    info = dev.absinfo(code)
    return info.min, info.max, info.resolution


def make_screen(dev):
    xmin, xmax, xres = axis(dev, e.ABS_MT_POSITION_X)
    ymin, ymax, yres = axis(dev, e.ABS_MT_POSITION_Y)
    smax = dev.absinfo(e.ABS_MT_SLOT).max
    caps = {
        e.EV_KEY: [e.BTN_TOUCH],
        e.EV_ABS: [
            (e.ABS_X, AbsInfo(0, xmin, xmax, 0, 0, xres)),
            (e.ABS_Y, AbsInfo(0, ymin, ymax, 0, 0, yres)),
            (e.ABS_MT_SLOT, AbsInfo(0, 0, smax, 0, 0, 0)),
            (e.ABS_MT_POSITION_X, AbsInfo(0, xmin, xmax, 0, 0, xres)),
            (e.ABS_MT_POSITION_Y, AbsInfo(0, ymin, ymax, 0, 0, yres)),
            (e.ABS_MT_TRACKING_ID, AbsInfo(0, 0, 65535, 0, 0, 0)),
        ],
    }
    ui = UInput(caps, name=SCREEN_NAME, vendor=0x1209, product=0x0001,
                version=1, bustype=e.BUS_VIRTUAL, phys="ally-touchpad/screen",
                input_props=[e.INPUT_PROP_DIRECT])
    return ui, smax + 1


def make_pad(width, height, xres, yres):
    caps = {
        # No BTN_LEFT on purpose: libinput then turns tap-to-click on by
        # default, and gamescope never changes libinput settings itself.
        e.EV_KEY: [e.BTN_TOUCH, *PAD_TOOLS],
        e.EV_ABS: [
            (e.ABS_X, AbsInfo(0, 0, width, 0, 0, xres)),
            (e.ABS_Y, AbsInfo(0, 0, height, 0, 0, yres)),
            (e.ABS_MT_SLOT, AbsInfo(0, 0, PAD_SLOTS - 1, 0, 0, 0)),
            (e.ABS_MT_POSITION_X, AbsInfo(0, 0, width, 0, 0, xres)),
            (e.ABS_MT_POSITION_Y, AbsInfo(0, 0, height, 0, 0, yres)),
            (e.ABS_MT_TRACKING_ID, AbsInfo(0, 0, 65535, 0, 0, 0)),
        ],
    }
    return UInput(caps, name=PAD_NAME, vendor=0x1209, product=0x0002,
                  version=1, bustype=e.BUS_VIRTUAL, phys="ally-touchpad/pad",
                  input_props=[e.INPUT_PROP_POINTER])




# -- region -----------------------------------------------------------------

CORNERS = ("bottom-right", "bottom-left", "top-right", "top-left")


def parse_size(text):
    """'50x50' or '50' (millimetres) -> (width, height)."""
    try:
        parts = [float(v) for v in text.lower().replace("mm", "").split("x")]
    except ValueError:
        parts = []
    if len(parts) == 1:
        parts *= 2
    if len(parts) != 2 or min(parts) <= 0:
        raise argparse.ArgumentTypeError("expected WIDTHxHEIGHT in mm, e.g. 50x50")
    return parts[0], parts[1]


def parse_region(text):
    try:
        x0, y0, x1, y1 = (float(v) for v in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("expected x0,y0,x1,y1, e.g. 0.6,0.45,1,1")
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise argparse.ArgumentTypeError(
            "values must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1")
    return x0, y0, x1, y1


def compute_region(xaxis, yaxis, size_mm=(50.0, 50.0), corner="bottom-right",
                   margin_mm=0.0, fractions=None):
    """Touchpad area in touchscreen units as (x0, y0, x1, y1).

    xaxis/yaxis are (min, max, resolution in units per mm).
    """
    xmin, xmax, xres = xaxis
    ymin, ymax, yres = yaxis
    if fractions is not None:
        fx0, fy0, fx1, fy1 = fractions
        return (round(xmin + fx0 * (xmax - xmin)), round(ymin + fy0 * (ymax - ymin)),
                round(xmin + fx1 * (xmax - xmin)), round(ymin + fy1 * (ymax - ymin)))
    if xres <= 0 or yres <= 0:
        raise ValueError("the touchscreen reports no resolution, use --region instead")
    w = min(round(size_mm[0] * xres), xmax - xmin)
    h = min(round(size_mm[1] * yres), ymax - ymin)
    mx = min(round(margin_mm * xres), xmax - xmin - w)
    my = min(round(margin_mm * yres), ymax - ymin - h)
    x0 = xmax - mx - w if corner.endswith("right") else xmin + mx
    y0 = ymax - my - h if corner.startswith("bottom") else ymin + my
    return x0, y0, x0 + w, y0 + h


def region_fractions(region, xaxis, yaxis):
    xmin, xmax, _ = xaxis
    ymin, ymax, _ = yaxis
    x0, y0, x1, y1 = region
    return ((x0 - xmin) / (xmax - xmin), (y0 - ymin) / (ymax - ymin),
            (x1 - xmin) / (xmax - xmin), (y1 - ymin) / (ymax - ymin))


# -- overlay ----------------------------------------------------------------


class Axis(tuple):
    """An analog axis used like a button in a combo, e.g. a trigger (ABS_Z)."""

    def __new__(cls, code):
        return super().__new__(cls, ("abs", code))

    @property
    def code(self):
        return self[1]


# Short names for the analog triggers of an Xbox-style gamepad.
AXIS_ALIASES = {"LT": "ABS_Z", "RT": "ABS_RZ"}


def parse_combo(text):
    """'BTN_THUMBL+BTN_THUMBR' -> key codes, 'LT'/'ABS_Z' -> Axis; 'none' -> ()."""
    if text.strip().lower() in ("", "none", "off"):
        return ()
    items = []
    for name in text.replace(",", "+").split("+"):
        name = name.strip().upper()
        name = AXIS_ALIASES.get(name, name)
        if name.startswith("ABS_"):
            code = e.ecodes.get(name)
            if code is None or code >= e.ABS_MT_SLOT:
                raise argparse.ArgumentTypeError("unknown axis %s" % name)
            items.append(Axis(code))
            continue
        if not name.startswith(("BTN_", "KEY_")):
            name = "BTN_" + name
        code = e.ecodes.get(name)
        if code is None:
            raise argparse.ArgumentTypeError("unknown button %s" % name)
        items.append(code)
    return tuple(items)


class GamepadWatcher:
    """Watches every gamepad (without grabbing it) for the buttons of some combos.

    Buttons count while pressed; an axis (trigger) counts while it is past
    `threshold` of its range.
    """

    SCAN_INTERVAL_S = 3.0

    def __init__(self, combos, threshold=0.5):
        self.combos = [frozenset(c) for c in combos if c]
        items = frozenset().union(*self.combos)
        self.keys = {i for i in items if not isinstance(i, Axis)}
        self.axes = {i.code for i in items if isinstance(i, Axis)}
        self.threshold = threshold
        self.devices = {}  # fd -> (InputDevice, held items, {axis code: limit})
        self.rejected = set()  # paths that have none of the combos
        self.next_scan = 0.0

    def scan(self, now):
        if not self.combos or now < self.next_scan:
            return
        self.next_scan = now + self.SCAN_INTERVAL_S
        paths = set(list_devices())
        self.rejected &= paths
        watched = {entry[0].path for entry in self.devices.values()}
        for path in sorted(paths - watched - self.rejected):
            try:
                dev = InputDevice(path)
                caps = dev.capabilities()
            except OSError:
                continue
            keys = set(caps.get(e.EV_KEY, []))
            absinfo = dict(caps.get(e.EV_ABS, []))

            def has(item):
                return item.code in absinfo if isinstance(item, Axis) else item in keys

            if dev.name not in OWN_NAMES and any(all(has(i) for i in c) for c in self.combos):
                limits = {code: info.min + self.threshold * (info.max - info.min)
                          for code, info in absinfo.items() if code in self.axes}
                self.devices[dev.fd] = (dev, set(), limits)
                log.info("watching %s (%s) for button combos", path, dev.name)
            else:
                self.rejected.add(path)
                dev.close()

    def fds(self):
        return list(self.devices)

    def read(self, fd):
        if fd not in self.devices:
            return
        dev, held, limits = self.devices[fd]
        try:
            for ev in dev.read():
                if ev.type == e.EV_KEY and ev.code in self.keys:
                    if ev.value:
                        held.add(ev.code)
                    else:
                        held.discard(ev.code)
                elif ev.type == e.EV_ABS and ev.code in limits:
                    if ev.value > limits[ev.code]:
                        held.add(Axis(ev.code))
                    else:
                        held.discard(Axis(ev.code))
        except BlockingIOError:
            pass
        except OSError:
            del self.devices[fd]
            dev.close()

    def is_held(self, codes):
        return any(codes <= entry[1] for entry in self.devices.values())

    def close(self):
        for entry in self.devices.values():
            entry[0].close()
        self.devices.clear()


class Combo:
    """A button combo that counts once it was held for hold_s seconds."""

    def __init__(self, watcher, codes, hold_s=0.0):
        self.watcher = watcher
        self.codes = frozenset(codes)
        self.hold_s = hold_s
        self.since = None
        self.active = False  # held long enough, right now
        self.fired = False

    def update(self, now):
        """Update `active`; returns True once per press, when it becomes active."""
        if not self.codes or not self.watcher.is_held(self.codes):
            self.since = None
            self.active = self.fired = False
            return False
        if self.since is None:
            self.since = now
        self.active = now - self.since >= self.hold_s
        if self.active and not self.fired:
            self.fired = True
            return True
        return False


class OverlayManager:
    """Runs ally_overlay.py when needed and tells it what to show."""

    FLASH_S = 2.0

    def __init__(self, mode, fractions, display=None):
        self.mode = mode  # "combo", "always" or "off"
        self.fractions = fractions
        self.display = display
        self.proc = None
        self.sent = None
        self.flash_until = 0.0
        self.next_spawn = 0.0
        self.last_visible = False

    def flash(self, now):
        self.flash_until = now + self.FLASH_S

    def update(self, now, combo_held, enabled):
        if self.mode == "off":
            return
        flashing = now < self.flash_until
        wanted = self.mode == "always" or combo_held or flashing
        # Nothing is shown while the region is off: no frame for an inactive area.
        visible = wanted and enabled
        reason = ("region off" if wanted and not enabled
                  else "always" if self.mode == "always" else "combo held" if combo_held
                  else "flash after switching on" if flashing else "nothing")
        if visible != self.last_visible:
            log.info("overlay %s (%s)", "show" if visible else "hide", reason)
            self.last_visible = visible
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None
        if self.proc is None:
            if not visible or now < self.next_spawn:
                return
            self.next_spawn = now + 3.0
            self.sent = None
            self._spawn()
            if self.proc is None:
                return
        state = (visible, enabled)
        if state == self.sent:
            return
        line = "state %d %d %.6f %.6f %.6f %.6f\n" % (visible, enabled, *self.fractions)
        try:
            self.proc.stdin.write(line.encode())
            self.proc.stdin.flush()
        except OSError:
            self.proc = None
            return
        self.sent = state

    def _spawn(self):
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ally_overlay.py")
        cmd = [sys.executable, "-I", script] + ([self.display] if self.display else [])
        env = {"PATH": "/usr/bin:/bin"}
        kwargs = {}
        if os.geteuid() == 0:
            # gamescope's Xwayland runs as the desktop user: draw as that user.
            owner = self._x_socket_owner()
            if owner is None:
                return  # no user X server yet, i.e. not in Game Mode
            uid, gid = owner
            kwargs.update(user=uid, group=gid, extra_groups=[])
            try:
                env["HOME"] = pwd.getpwuid(uid).pw_dir
            except KeyError:
                pass
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, env=env, **kwargs)
        except OSError as ex:
            log.warning("cannot start the overlay: %s", ex)
            self.proc = None

    @staticmethod
    def _x_socket_owner():
        for path in sorted(glob.glob("/tmp/.X11-unix/X*")):
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_uid != 0:
                return st.st_uid, st.st_gid
        return None

    def close(self):
        if self.proc is None:
            return
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
        self.proc = None


# -- main loop --------------------------------------------------------------


def run(args):
    stop = False
    toggle_requested = False

    def on_term(signum, frame):
        nonlocal stop
        stop = True

    def on_usr1(signum, frame):
        nonlocal toggle_requested
        toggle_requested = True

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    signal.signal(signal.SIGUSR1, on_usr1)

    router = None
    overlay = None
    uinputs = []
    overlay_codes = args.overlay_combo if args.overlay == "combo" else ()
    gamepads = GamepadWatcher([overlay_codes, args.toggle_combo], args.trigger_threshold)
    overlay_combo = Combo(gamepads, overlay_codes, OVERLAY_COMBO_HOLD_S)
    toggle_combo = Combo(gamepads, args.toggle_combo,
                         args.toggle_hold_time if args.toggle_mode == "hold" else 0.0)
    momentary = bool(args.toggle_combo) and args.toggle_mode == "while"
    waiting_logged = False

    try:
        while not stop:
            dev = find_device(args)
            if dev is None:
                if not waiting_logged:
                    log.info("waiting for touchscreen %r", args.device or args.device_name)
                    waiting_logged = True
                time.sleep(2)
                continue
            waiting_logged = False
            log.info("using %s (%s)", dev.path, dev.name)

            if router is None:
                xaxis = axis(dev, e.ABS_MT_POSITION_X)
                yaxis = axis(dev, e.ABS_MT_POSITION_Y)
                region = compute_region(xaxis, yaxis, args.size, args.corner, args.margin,
                                        args.region)
                rw, rh = region[2] - region[0], region[3] - region[1]
                log.info("touchpad region %s units, %.0f x %.0f mm",
                         region, rw / max(xaxis[2], 1), rh / max(yaxis[2], 1))

                if args.dry_run:
                    screen_sink, pad_sink, nslots = LogSink("screen"), LogSink("pad"), 10
                else:
                    screen_sink, nslots = make_screen(dev)
                    uinputs.append(screen_sink)
                    pad_sink = make_pad(rw, rh, xaxis[2], yaxis[2])
                    uinputs.append(pad_sink)
                    log.info("created %r and %r", SCREEN_NAME, PAD_NAME)

                overlay = OverlayManager(args.overlay, region_fractions(region, xaxis, yaxis),
                                         args.overlay_display)
                router = Router(region,
                                Target(screen_sink, nslots, is_pad=False),
                                Target(pad_sink, PAD_SLOTS, is_pad=True),
                                toggle_max_move=TOGGLE_MAX_MOVE_MM * max(xaxis[2], 1),
                                enabled=not (args.start_disabled or momentary),
                                on_toggle=lambda enabled: overlay.flash(time.monotonic()),
                                gesture=not (args.no_gesture or momentary))
                log.info("touchpad region %s", "ON" if router.enabled else "OFF")

            if not args.dry_run:
                dev.grab()
            router.reset_source(dev.absinfo(e.ABS_MT_SLOT).value)

            try:
                while not stop:
                    ready, _, _ = select.select([dev.fd] + gamepads.fds(), [], [], 0.1)
                    now = time.monotonic()
                    for fd in ready:
                        if fd == dev.fd:
                            for ev in dev.read():
                                router.feed(ev.type, ev.code, ev.value, now)
                        else:
                            gamepads.read(fd)
                    router.tick(now)
                    if toggle_requested:
                        toggle_requested = False
                        router.set_enabled(not router.enabled)
                    gamepads.scan(now)
                    overlay_combo.update(now)
                    toggle_fired = toggle_combo.update(now)
                    if momentary:
                        # The touchpad is on only while the combo is held.
                        if toggle_combo.active != router.enabled:
                            router.set_enabled(toggle_combo.active, notify=False)
                    elif toggle_fired:
                        router.set_enabled(not router.enabled)
                    overlay.update(now, overlay_combo.active or (momentary and toggle_combo.active),
                                   router.enabled)
            except OSError as ex:
                if ex.errno not in (errno.ENODEV, errno.EIO):
                    raise
                log.warning("touchscreen went away (%s), waiting for it", ex)
                router.reset_source(0)
                time.sleep(0.5)
            finally:
                try:
                    if not args.dry_run:
                        dev.ungrab()
                except OSError:
                    pass
                dev.close()
    finally:
        if router is not None:
            router.reset_source(0)
        if overlay is not None:
            overlay.close()
        gamepads.close()
        for ui in uinputs:
            ui.close()


def main(argv=None):
    p = argparse.ArgumentParser(
        description="Use a corner of a touchscreen as a touchpad (works in gamescope).")
    g = p.add_argument_group("touchpad region")
    g.add_argument("--size", type=parse_size, default=(50.0, 50.0), metavar="WxH",
                   help="size in mm (default 50x50)")
    g.add_argument("--corner", choices=CORNERS, default="bottom-right",
                   help="screen corner (default %(default)s)")
    g.add_argument("--margin", type=float, default=0.0, metavar="MM",
                   help="distance from both screen edges in mm (default 0)")
    g.add_argument("--region", type=parse_region, metavar="X0,Y0,X1,Y1",
                   help="instead of size/corner: area as fractions of the screen")
    g.add_argument("--start-disabled", action="store_true",
                   help="start with the touchpad region off")

    g = p.add_argument_group("switching on and off")
    g.add_argument("--toggle-combo", type=parse_combo, default=(), metavar="BTN_A+BTN_B",
                   help="gamepad buttons that switch the touchpad region (default: none)")
    g.add_argument("--toggle-mode", choices=("press", "hold", "while"), default="press",
                   help="press: pressing the combo once switches on/off; hold: holding it for "
                        "--toggle-hold-time switches on/off; while: the region is on only "
                        "while the combo is held (default %(default)s)")
    g.add_argument("--toggle-hold-time", type=float, default=1.0, metavar="SECONDS",
                   help="how long to hold the combo in hold mode (default %(default)s)")
    g.add_argument("--no-gesture", action="store_true",
                   help="turn off the three-finger toggle gesture")
    g.add_argument("--trigger-threshold", type=float, default=0.5, metavar="0..1",
                   help="how far a trigger (LT/RT, ABS_Z/ABS_RZ) must be pressed to count in "
                        "a combo, as a fraction of its travel (default %(default)s)")

    g = p.add_argument_group("overlay")
    g.add_argument("--overlay", choices=("combo", "always", "off"), default="combo",
                   help="when to show the region in Game Mode: while the combo is held "
                        "(and briefly after toggling), always, or never (default %(default)s)")
    g.add_argument("--overlay-combo", type=parse_combo, default=parse_combo("BTN_THUMBL+BTN_THUMBR"),
                   metavar="BTN_A+BTN_B",
                   help="gamepad buttons to hold to show the region (default: both stick "
                        "clicks, BTN_THUMBL+BTN_THUMBR)")
    g.add_argument("--overlay-display", metavar=":N",
                   help="X display of gamescope (default: found automatically)")

    g = p.add_argument_group("device")
    g.add_argument("--device-name", default=DEFAULT_DEVICE_NAME,
                   help="name of the touchscreen (default %(default)r)")
    g.add_argument("--device", help="event node instead of a name, e.g. event8")

    p.add_argument("--dry-run", action="store_true",
                   help="do not grab or create devices, only log where touches go")
    p.add_argument("--debug", action="store_true")
    p.add_argument("--version", action="version", version=VERSION)
    args = p.parse_args(argv)
    if args.overlay == "combo" and not args.overlay_combo:
        args.overlay = "off"
    if args.toggle_hold_time < 0:
        p.error("--toggle-hold-time must not be negative")
    if not 0 <= args.trigger_threshold < 1:
        p.error("--trigger-threshold must be at least 0 and below 1")

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(levelname)s %(message)s")
    if (args.toggle_combo and args.overlay == "combo"
            and set(args.toggle_combo) == set(args.overlay_combo) and args.toggle_mode != "while"):
        log.warning("--toggle-combo is the same as --overlay-combo: showing the region "
                    "will also switch it")
    try:
        run(args)
    except PermissionError as ex:
        log.error("%s - run as root (or via the systemd service)", ex)
        return 1
    except ValueError as ex:
        log.error("%s", ex)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
