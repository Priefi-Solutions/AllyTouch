#!/usr/bin/env python3
"""Shows the touchpad region as a gamescope external overlay.

Started and controlled by ally_touchpad.py over stdin, one line per change:

    state <visible 0|1> <enabled 0|1> <x0> <y0> <x1> <y1>

with x0..y1 as fractions of the screen. The overlay only ever appears inside
gamescope (Steam Game Mode): it looks for the Xwayland server that gamescope
marks as its first one and does nothing anywhere else. Overlay windows never
receive input in gamescope, and the window's input shape is empty as well.

Gamescope 3.17 and older paint only ONE external overlay at a time and pick
the most opaque one; the Steam performance overlay (mangoapp) is just as opaque
as ours, so the two would take turns. While the region is shown, other
external overlays are therefore set one step below full opacity (0xFFFFFFFE,
which looks the same) and restored afterwards. Newer gamescope paints all
overlays, so nothing visible changes there.

Run "ally_overlay.py --list" to see the overlay windows gamescope knows.

It is a separate process on purpose: Xlib ends the process when the X server
goes away (e.g. switching to Desktop Mode), and the input daemon must survive
that. The daemon starts it again when it is needed.
"""

import ctypes
import ctypes.util
import glob
import os
import select
import signal
import sys
import time

c_int, c_uint, c_long, c_ulong, c_void_p, c_char_p = (
    ctypes.c_int, ctypes.c_uint, ctypes.c_long, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_char_p)


class XVisualInfo(ctypes.Structure):
    _fields_ = [("visual", c_void_p), ("visualid", c_ulong), ("screen", c_int),
                ("depth", c_int), ("c_class", c_int), ("red_mask", c_ulong),
                ("green_mask", c_ulong), ("blue_mask", c_ulong),
                ("colormap_size", c_int), ("bits_per_rgb", c_int)]


class XSetWindowAttributes(ctypes.Structure):
    _fields_ = [("background_pixmap", c_ulong), ("background_pixel", c_ulong),
                ("border_pixmap", c_ulong), ("border_pixel", c_ulong),
                ("bit_gravity", c_int), ("win_gravity", c_int),
                ("backing_store", c_int), ("backing_planes", c_ulong),
                ("backing_pixel", c_ulong), ("save_under", c_int),
                ("event_mask", c_long), ("do_not_propagate_mask", c_long),
                ("override_redirect", c_int), ("colormap", c_ulong), ("cursor", c_ulong)]


def _lib(name, fallback):
    return ctypes.CDLL(ctypes.util.find_library(name) or fallback)


X = _lib("X11", "libX11.so.6")
try:
    XEXT = _lib("Xext", "libXext.so.6")
except OSError:
    XEXT = None


def _proto(lib, name, restype, *argtypes):
    f = getattr(lib, name)
    f.restype = restype
    f.argtypes = argtypes
    return f


XOpenDisplay = _proto(X, "XOpenDisplay", c_void_p, c_char_p)
XCloseDisplay = _proto(X, "XCloseDisplay", c_int, c_void_p)
XDefaultScreen = _proto(X, "XDefaultScreen", c_int, c_void_p)
XRootWindow = _proto(X, "XRootWindow", c_ulong, c_void_p, c_int)
XDisplayWidth = _proto(X, "XDisplayWidth", c_int, c_void_p, c_int)
XDisplayHeight = _proto(X, "XDisplayHeight", c_int, c_void_p, c_int)
XMatchVisualInfo = _proto(X, "XMatchVisualInfo", c_int, c_void_p, c_int, c_int, c_int,
                          ctypes.POINTER(XVisualInfo))
XCreateColormap = _proto(X, "XCreateColormap", c_ulong, c_void_p, c_ulong, c_void_p, c_int)
XCreateWindow = _proto(X, "XCreateWindow", c_ulong, c_void_p, c_ulong, c_int, c_int, c_uint,
                       c_uint, c_uint, c_int, c_uint, c_void_p, c_ulong,
                       ctypes.POINTER(XSetWindowAttributes))
XCreatePixmap = _proto(X, "XCreatePixmap", c_ulong, c_void_p, c_ulong, c_uint, c_uint, c_uint)
XFreePixmap = _proto(X, "XFreePixmap", c_int, c_void_p, c_ulong)
XCreateGC = _proto(X, "XCreateGC", c_void_p, c_void_p, c_ulong, c_ulong, c_void_p)
XFreeGC = _proto(X, "XFreeGC", c_int, c_void_p, c_void_p)
XSetForeground = _proto(X, "XSetForeground", c_int, c_void_p, c_void_p, c_ulong)
XFillRectangle = _proto(X, "XFillRectangle", c_int, c_void_p, c_ulong, c_void_p, c_int, c_int,
                        c_uint, c_uint)
XSetWindowBackgroundPixmap = _proto(X, "XSetWindowBackgroundPixmap", c_int, c_void_p, c_ulong,
                                    c_ulong)
XClearWindow = _proto(X, "XClearWindow", c_int, c_void_p, c_ulong)
XInternAtom = _proto(X, "XInternAtom", c_ulong, c_void_p, c_char_p, c_int)
XChangeProperty = _proto(X, "XChangeProperty", c_int, c_void_p, c_ulong, c_ulong, c_ulong, c_int,
                         c_int, c_void_p, c_int)
XGetWindowProperty = _proto(X, "XGetWindowProperty", c_int, c_void_p, c_ulong, c_ulong, c_long,
                            c_long, c_int, c_ulong, ctypes.POINTER(c_ulong),
                            ctypes.POINTER(c_int), ctypes.POINTER(c_ulong),
                            ctypes.POINTER(c_ulong), ctypes.POINTER(c_void_p))
XFree = _proto(X, "XFree", c_int, c_void_p)
XDeleteProperty = _proto(X, "XDeleteProperty", c_int, c_void_p, c_ulong, c_ulong)
XQueryTree = _proto(X, "XQueryTree", c_int, c_void_p, c_ulong, ctypes.POINTER(c_ulong),
                    ctypes.POINTER(c_ulong), ctypes.POINTER(ctypes.POINTER(c_ulong)),
                    ctypes.POINTER(c_uint))
XFetchName = _proto(X, "XFetchName", c_int, c_void_p, c_ulong, ctypes.POINTER(c_char_p))
XSync = _proto(X, "XSync", c_int, c_void_p, c_int)
XStoreName = _proto(X, "XStoreName", c_int, c_void_p, c_ulong, c_char_p)
XMapRaised = _proto(X, "XMapRaised", c_int, c_void_p, c_ulong)
XUnmapWindow = _proto(X, "XUnmapWindow", c_int, c_void_p, c_ulong)
XFlush = _proto(X, "XFlush", c_int, c_void_p)
XConnectionNumber = _proto(X, "XConnectionNumber", c_int, c_void_p)
XPending = _proto(X, "XPending", c_int, c_void_p)
XNextEvent = _proto(X, "XNextEvent", c_int, c_void_p, c_void_p)

ERROR_HANDLER = ctypes.CFUNCTYPE(c_int, c_void_p, c_void_p)
IO_ERROR_HANDLER = ctypes.CFUNCTYPE(c_int, c_void_p)
XSetErrorHandler = _proto(X, "XSetErrorHandler", c_void_p, ERROR_HANDLER)
XSetIOErrorHandler = _proto(X, "XSetIOErrorHandler", c_void_p, IO_ERROR_HANDLER)

if XEXT is not None:
    XShapeCombineRectangles = _proto(XEXT, "XShapeCombineRectangles", None, c_void_p, c_ulong,
                                     c_int, c_int, c_int, c_void_p, c_int, c_int, c_int)

TRUE_COLOR = 4
INPUT_OUTPUT = 1
CW_BACK_PIXEL = 1 << 1
CW_BORDER_PIXEL = 1 << 3
CW_OVERRIDE_REDIRECT = 1 << 9
CW_COLORMAP = 1 << 13
PROP_MODE_REPLACE = 0
XA_CARDINAL = 6
SHAPE_INPUT = 2
SHAPE_SET = 0

OPAQUE = 0xFFFFFFFF
JUST_BELOW_OPAQUE = OPAQUE - 1  # looks the same, but loses the "most opaque" pick
SUPPRESS_INTERVAL_S = 0.3
BORDER_PX = 4


def log(msg):
    print("overlay: " + msg, file=sys.stderr, flush=True)


@ERROR_HANDLER
def _on_error(dpy, event):
    # e.g. BadWindow when another overlay window closes while we look at it
    return 0


@IO_ERROR_HANDLER
def _on_io_error(dpy):
    log("lost the X server, exiting")
    os._exit(0)


def argb(a, r, g, b):
    """Premultiplied ARGB pixel."""
    return (a << 24) | ((r * a // 255) << 16) | ((g * a // 255) << 8) | (b * a // 255)


def get_cardinal(dpy, win, name):
    """Value of a 32-bit CARDINAL property, or None if it is not set."""
    atom = XInternAtom(dpy, name, 1)
    if not atom:
        return None
    rtype, rformat = c_ulong(), c_int()
    nitems, after, data = c_ulong(), c_ulong(), c_void_p()
    status = XGetWindowProperty(dpy, win, atom, 0, 1, 0, XA_CARDINAL, ctypes.byref(rtype),
                                ctypes.byref(rformat), ctypes.byref(nitems),
                                ctypes.byref(after), ctypes.byref(data))
    try:
        if status != 0 or not data.value or nitems.value < 1 or rformat.value != 32:
            return None
        return ctypes.cast(data, ctypes.POINTER(c_ulong))[0] & 0xFFFFFFFF
    finally:
        if data.value:
            XFree(data)


def set_cardinal(dpy, win, name, value):
    data = (c_ulong * 1)(value)
    XChangeProperty(dpy, win, XInternAtom(dpy, name, 0), XA_CARDINAL, 32,
                    PROP_MODE_REPLACE, data, 1)


def delete_property(dpy, win, name):
    atom = XInternAtom(dpy, name, 1)
    if atom:
        XDeleteProperty(dpy, win, atom)


def top_level_windows(dpy, root):
    """Children of the root window, bottom to top."""
    root_ret, parent_ret = c_ulong(), c_ulong()
    children, n = ctypes.POINTER(c_ulong)(), c_uint()
    if not XQueryTree(dpy, root, ctypes.byref(root_ret), ctypes.byref(parent_ret),
                      ctypes.byref(children), ctypes.byref(n)):
        return []
    try:
        return [children[i] for i in range(n.value)]
    finally:
        if children:
            XFree(children)


def window_name(dpy, win):
    name = c_char_p()
    if XFetchName(dpy, win, ctypes.byref(name)) and name.value is not None:
        text = name.value.decode(errors="replace")
        XFree(name)
        return text
    return ""


def find_gamescope_display(forced=None):
    """Return (dpy, name) of gamescope's first Xwayland, or (None, None)."""
    names = [forced] if forced else [
        ":" + os.path.basename(p)[1:] for p in sorted(glob.glob("/tmp/.X11-unix/X*"))]
    for name in names:
        dpy = XOpenDisplay(name.encode())
        if not dpy:
            continue
        root = XRootWindow(dpy, XDefaultScreen(dpy))
        if get_cardinal(dpy, root, b"GAMESCOPE_XWAYLAND_SERVER_ID") == 0:
            return dpy, name
        XCloseDisplay(dpy)
    return None, None


class Overlay:
    def __init__(self, dpy):
        self.dpy = dpy
        scr = XDefaultScreen(dpy)
        self.root = XRootWindow(dpy, scr)
        self.width = XDisplayWidth(dpy, scr)
        self.height = XDisplayHeight(dpy, scr)

        vinfo = XVisualInfo()
        if not XMatchVisualInfo(dpy, scr, 32, TRUE_COLOR, ctypes.byref(vinfo)):
            raise RuntimeError("no 32-bit visual")
        attrs = XSetWindowAttributes()
        attrs.colormap = XCreateColormap(dpy, self.root, vinfo.visual, 0)
        attrs.border_pixel = 0
        attrs.background_pixel = 0
        attrs.override_redirect = 1
        self.win = XCreateWindow(
            dpy, self.root, 0, 0, self.width, self.height, 0, 32, INPUT_OUTPUT, vinfo.visual,
            CW_COLORMAP | CW_BORDER_PIXEL | CW_BACK_PIXEL | CW_OVERRIDE_REDIRECT,
            ctypes.byref(attrs))
        XStoreName(dpy, self.win, b"ally-touchpad overlay")
        if XEXT is not None:
            XShapeCombineRectangles(dpy, self.win, SHAPE_INPUT, 0, 0, None, 0, SHAPE_SET, 0)
        self._set_cardinal(b"GAMESCOPE_EXTERNAL_OVERLAY", 1)
        self._set_cardinal(b"_NET_WM_WINDOW_OPACITY", 0)
        self.shown = False
        self.drawn = None
        self.lowered = {}  # window -> its original opacity (None = no property)
        XFlush(dpy)

    def _set_cardinal(self, name, value):
        set_cardinal(self.dpy, self.win, name, value)

    def other_overlays(self):
        return [w for w in top_level_windows(self.dpy, self.root)
                if w != self.win and get_cardinal(self.dpy, w, b"GAMESCOPE_EXTERNAL_OVERLAY")]

    def suppress_others(self):
        """Put every other fully opaque external overlay just below full opacity."""
        for w in self.other_overlays():
            opacity = get_cardinal(self.dpy, w, b"_NET_WM_WINDOW_OPACITY")
            if (OPAQUE if opacity is None else opacity) != OPAQUE:
                continue
            if w not in self.lowered:
                log("lowering other overlay 0x%x (%s), opacity was %s" % (
                    w, window_name(self.dpy, w) or "?",
                    "unset" if opacity is None else "0x%08x" % opacity))
            else:
                log("other overlay 0x%x went back to full opacity, lowering again" % w)
            self.lowered.setdefault(w, opacity)
            set_cardinal(self.dpy, w, b"_NET_WM_WINDOW_OPACITY", JUST_BELOW_OPAQUE)
        XFlush(self.dpy)

    def restore_others(self):
        if self.lowered:
            log("restoring %d other overlay(s)" % len(self.lowered))
        for w, original in self.lowered.items():
            # Only undo our own change; leave it if someone changed it since.
            if get_cardinal(self.dpy, w, b"_NET_WM_WINDOW_OPACITY") != JUST_BELOW_OPAQUE:
                continue
            if original is None:
                delete_property(self.dpy, w, b"_NET_WM_WINDOW_OPACITY")
            else:
                set_cardinal(self.dpy, w, b"_NET_WM_WINDOW_OPACITY", original)
        self.lowered.clear()
        XSync(self.dpy, 0)

    def draw(self, enabled, region):
        if self.drawn == (enabled, region):
            return
        self.drawn = (enabled, region)
        fx0, fy0, fx1, fy1 = region
        x0, y0 = round(fx0 * self.width), round(fy0 * self.height)
        x1, y1 = round(fx1 * self.width), round(fy1 * self.height)
        w, h = max(x1 - x0, 1), max(y1 - y0, 1)
        b = min(BORDER_PX, w // 2, h // 2)

        dpy = self.dpy
        pix = XCreatePixmap(dpy, self.win, self.width, self.height, 32)
        gc = XCreateGC(dpy, pix, 0, None)
        XSetForeground(dpy, gc, 0)
        XFillRectangle(dpy, pix, gc, 0, 0, self.width, self.height)
        if enabled:
            fill, border = argb(0x40, 0x30, 0xC8, 0xFF), argb(0xE0, 0x30, 0xC8, 0xFF)
        else:
            fill, border = argb(0x18, 0x80, 0x80, 0x80), argb(0x90, 0xA0, 0xA0, 0xA0)
        XSetForeground(dpy, gc, fill)
        XFillRectangle(dpy, pix, gc, x0, y0, w, h)
        XSetForeground(dpy, gc, border)
        XFillRectangle(dpy, pix, gc, x0, y0, w, b)
        XFillRectangle(dpy, pix, gc, x0, y0 + h - b, w, b)
        XFillRectangle(dpy, pix, gc, x0, y0, b, h)
        XFillRectangle(dpy, pix, gc, x0 + w - b, y0, b, h)
        XFreeGC(dpy, gc)
        XSetWindowBackgroundPixmap(dpy, self.win, pix)
        XFreePixmap(dpy, pix)
        XClearWindow(dpy, self.win)
        XFlush(dpy)

    def set_visible(self, visible):
        if visible == self.shown:
            return
        self.shown = visible
        log("frame %s" % ("shown" if visible else "hidden"))
        if visible:
            self.suppress_others()
            self._set_cardinal(b"_NET_WM_WINDOW_OPACITY", OPAQUE)
            XMapRaised(self.dpy, self.win)
        else:
            self._set_cardinal(b"_NET_WM_WINDOW_OPACITY", 0)
            XUnmapWindow(self.dpy, self.win)
            self.restore_others()
        XFlush(self.dpy)

    def drain(self):
        event = ctypes.create_string_buffer(256)  # XEvent is 192 bytes
        while XPending(self.dpy):
            XNextEvent(self.dpy, event)


def parse_state(line):
    parts = line.split()
    if len(parts) != 7 or parts[0] != "state":
        return None
    return (parts[1] == "1", parts[2] == "1", tuple(float(v) for v in parts[3:7]))


def list_overlays(forced):
    """Diagnostics: print every top-level window of gamescope's first Xwayland."""
    dpy, name = find_gamescope_display(forced)
    if not dpy:
        print("no gamescope display found (only works in Game Mode)")
        return 1
    root = XRootWindow(dpy, XDefaultScreen(dpy))
    print("gamescope display %s, windows bottom to top:" % name)
    print("%-10s %-8s %-8s %-11s %-8s %s" % ("window", "pid", "overlay", "opacity", "msgtype", "name"))
    for w in top_level_windows(dpy, root):
        overlay = get_cardinal(dpy, w, b"GAMESCOPE_EXTERNAL_OVERLAY")
        opacity = get_cardinal(dpy, w, b"_NET_WM_WINDOW_OPACITY")
        msgtype = get_cardinal(dpy, w, b"GAMESCOPE_MANGOAPP_MSG_TYPE")
        pid = get_cardinal(dpy, w, b"_NET_WM_PID")
        print("0x%-8x %-8s %-8s %-11s %-8s %s" % (
            w, pid if pid is not None else "-", overlay if overlay is not None else "-",
            "0x%08x" % opacity if opacity is not None else "(unset)",
            msgtype if msgtype is not None else "-", window_name(dpy, w)))
    XCloseDisplay(dpy)
    return 0


def main():
    args = sys.argv[1:]
    XSetErrorHandler(_on_error)
    XSetIOErrorHandler(_on_io_error)
    if args[:1] == ["--list"]:
        return list_overlays(args[1] if len(args) > 1 else os.environ.get("ALLY_OVERLAY_DISPLAY"))

    forced = args[0] if args else os.environ.get("ALLY_OVERLAY_DISPLAY")
    # "systemctl kill -s USR1" without --kill-whom=main would hit us too.
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
    # Stopping the service: leave through the finally below, restoring other overlays.
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))

    holder = []
    try:
        return run(forced, holder)
    finally:
        if holder:
            holder[0].restore_others()


def run(forced, holder):
    stdin = sys.stdin.buffer.raw
    buf = b""
    state = None
    overlay = None
    next_try = 0.0
    next_suppress = 0.0

    while True:
        now = time.monotonic()
        if overlay is None and state is not None and state[0] and now >= next_try:
            dpy, name = find_gamescope_display(forced)
            if dpy:
                overlay = Overlay(dpy)
                holder.append(overlay)
                log("using gamescope display %s (%dx%d)" % (name, overlay.width, overlay.height))
            else:
                next_try = now + 2.0

        if overlay is not None and state is not None:
            visible, enabled, region = state
            overlay.draw(enabled, region)
            overlay.set_visible(visible)
            if overlay.shown and now >= next_suppress:
                # Keep winning against overlays that appear or reset themselves.
                overlay.suppress_others()
                next_suppress = now + SUPPRESS_INTERVAL_S

        fds = [stdin]
        if overlay is not None:
            fds.append(XConnectionNumber(overlay.dpy))
            overlay.drain()
        if overlay is not None and overlay.shown:
            timeout = SUPPRESS_INTERVAL_S
        elif overlay is None and state is not None and state[0]:
            timeout = 2.0
        else:
            timeout = None
        ready, _, _ = select.select(fds, [], [], timeout)

        if stdin in ready:
            chunk = os.read(stdin.fileno(), 4096)
            if not chunk:
                return 0  # the daemon went away
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                parsed = parse_state(line.decode(errors="replace"))
                if parsed:
                    state = parsed


if __name__ == "__main__":
    sys.exit(main())
