"""The few X11 calls the app needs, through ctypes (libX11 is on every X desktop).

Used to find VMD's two windows, take them away from the window manager so Qt
can embed them, and pass keyboard focus to them while the mouse is over them.

Why the focus part: an X window embedded in another application's window
gets no keyboard focus from the window manager (it only manages top-level
windows), so typing into VMD's selection field would go to the terminal.
The app therefore watches the pointer entering and leaving the embedded VMD
windows (any client may listen to those events) and moves the keyboard focus
with it.
"""

from __future__ import annotations

import ctypes
import ctypes.util
from dataclasses import dataclass

_c_ulong, _c_int, _c_long, _c_void_p = ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p
Window = _c_ulong

ENTER_NOTIFY, LEAVE_NOTIFY = 7, 8
ENTER_WINDOW_MASK, LEAVE_WINDOW_MASK = 1 << 4, 1 << 5
NOTIFY_INFERIOR = 2
REVERT_TO_PARENT = 2
CURRENT_TIME = 0


class _XCrossingEvent(ctypes.Structure):
    _fields_ = [("type", _c_int), ("serial", _c_ulong), ("send_event", _c_int),
                ("display", _c_void_p), ("window", Window), ("root", Window),
                ("subwindow", Window), ("time", _c_ulong), ("x", _c_int), ("y", _c_int),
                ("x_root", _c_int), ("y_root", _c_int), ("mode", _c_int), ("detail", _c_int),
                ("same_screen", _c_int), ("focus", _c_int), ("state", ctypes.c_uint)]


class _XEvent(ctypes.Union):
    _fields_ = [("type", _c_int), ("xcrossing", _XCrossingEvent), ("pad", _c_long * 24)]


@dataclass
class Crossing:
    kind: str        # "enter" or "leave"
    window: int


_lib = None


def _xlib():
    global _lib
    if _lib is None:
        name = ctypes.util.find_library("X11") or "libX11.so.6"
        lib = ctypes.cdll.LoadLibrary(name)
        lib.XOpenDisplay.restype = _c_void_p
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XCloseDisplay.argtypes = [_c_void_p]
        lib.XDefaultRootWindow.restype = Window
        lib.XDefaultRootWindow.argtypes = [_c_void_p]
        lib.XInternAtom.restype = _c_ulong
        lib.XInternAtom.argtypes = [_c_void_p, ctypes.c_char_p, _c_int]
        lib.XGetWindowProperty.argtypes = [
            _c_void_p, Window, _c_ulong, _c_long, _c_long, _c_int, _c_ulong,
            ctypes.POINTER(_c_ulong), ctypes.POINTER(_c_int), ctypes.POINTER(_c_ulong),
            ctypes.POINTER(_c_ulong), ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte))]
        lib.XFree.argtypes = [_c_void_p]
        lib.XUnmapWindow.argtypes = [_c_void_p, Window]
        lib.XMapWindow.argtypes = [_c_void_p, Window]
        lib.XSync.argtypes = [_c_void_p, _c_int]
        lib.XFlush.argtypes = [_c_void_p]
        lib.XSelectInput.argtypes = [_c_void_p, Window, _c_long]
        lib.XSetInputFocus.argtypes = [_c_void_p, Window, _c_int, _c_ulong]
        lib.XConnectionNumber.argtypes = [_c_void_p]
        lib.XPending.argtypes = [_c_void_p]
        lib.XNextEvent.argtypes = [_c_void_p, ctypes.POINTER(_XEvent)]
        lib.XQueryTree.argtypes = [_c_void_p, Window, ctypes.POINTER(Window),
                                   ctypes.POINTER(Window),
                                   ctypes.POINTER(ctypes.POINTER(Window)),
                                   ctypes.POINTER(ctypes.c_uint)]
        lib.XSetErrorHandler.restype = _c_void_p
        lib.XSetErrorHandler.argtypes = [_c_void_p]
        _lib = lib
    return _lib


# X errors (a window that vanished between two calls) must not kill the app:
# the default handler calls exit().
_ERROR_HANDLER_TYPE = ctypes.CFUNCTYPE(_c_int, _c_void_p, _c_void_p)
_ignore_errors = _ERROR_HANDLER_TYPE(lambda display, event: 0)


class Display:
    """One connection to the X server, separate from Qt's own."""

    def __init__(self, name: str | None = None) -> None:
        self.x = _xlib()
        self.x.XSetErrorHandler(ctypes.cast(_ignore_errors, _c_void_p))
        self.dpy = self.x.XOpenDisplay(name.encode() if name else None)
        if not self.dpy:
            raise OSError("Cannot connect to the X server (is DISPLAY set? The app needs an "
                          "X11 session, or XWayland)")
        self.root = self.x.XDefaultRootWindow(self.dpy)
        self._atoms: dict[str, int] = {}

    def close(self) -> None:
        if self.dpy:
            self.x.XCloseDisplay(self.dpy)
            self.dpy = None

    def fileno(self) -> int:
        return self.x.XConnectionNumber(self.dpy)

    def atom(self, name: str) -> int:
        if name not in self._atoms:
            self._atoms[name] = self.x.XInternAtom(self.dpy, name.encode(), 0)
        return self._atoms[name]

    def _property(self, window: int, name: str):
        at, fmt, n, rest = _c_ulong(), _c_int(), _c_ulong(), _c_ulong()
        data = ctypes.POINTER(ctypes.c_ubyte)()
        status = self.x.XGetWindowProperty(
            self.dpy, window, self.atom(name), 0, 1 << 16, 0, 0, ctypes.byref(at),
            ctypes.byref(fmt), ctypes.byref(n), ctypes.byref(rest), ctypes.byref(data))
        if status != 0 or not data:
            return None
        try:
            if fmt.value == 32:   # Xlib returns 32-bit items as C longs
                return list(ctypes.cast(data, ctypes.POINTER(_c_ulong))[: n.value])
            return bytes(data[: n.value * (fmt.value // 8)])
        finally:
            self.x.XFree(data)

    # ------------------------------------------------------------- windows
    def client_windows(self) -> list[int]:
        """Top-level windows the window manager knows (_NET_CLIENT_LIST)."""
        return list(self._property(self.root, "_NET_CLIENT_LIST") or [])

    def window_name(self, window: int) -> str:
        raw = self._property(window, "_NET_WM_NAME") or self._property(window, "WM_NAME") or b""
        return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else ""

    def active_window(self) -> int | None:
        """The window the window manager considers active (_NET_ACTIVE_WINDOW)."""
        value = self._property(self.root, "_NET_ACTIVE_WINDOW")
        return int(value[0]) if value else None

    def window_pid(self, window: int) -> int | None:
        value = self._property(window, "_NET_WM_PID")
        return int(value[0]) if value else None

    def parent(self, window: int) -> int | None:
        root, parent = Window(), Window()
        children = ctypes.POINTER(Window)()
        count = ctypes.c_uint()
        if not self.x.XQueryTree(self.dpy, window, ctypes.byref(root), ctypes.byref(parent),
                                 ctypes.byref(children), ctypes.byref(count)):
            return None
        if children:
            self.x.XFree(children)
        return parent.value

    def unmap(self, window: int) -> None:
        """Hide a top-level window, so the window manager lets go of it."""
        self.x.XUnmapWindow(self.dpy, window)
        self.x.XSync(self.dpy, 0)

    # ------------------------------------------------------------- focus
    def watch_crossing(self, window: int) -> None:
        self.x.XSelectInput(self.dpy, window, ENTER_WINDOW_MASK | LEAVE_WINDOW_MASK)
        self.x.XFlush(self.dpy)

    def focus(self, window: int) -> None:
        self.x.XSetInputFocus(self.dpy, window, REVERT_TO_PARENT, CURRENT_TIME)
        self.x.XFlush(self.dpy)

    def pending_crossings(self) -> list[Crossing]:
        out = []
        ev = _XEvent()
        while self.x.XPending(self.dpy):
            self.x.XNextEvent(self.dpy, ctypes.byref(ev))
            if ev.type in (ENTER_NOTIFY, LEAVE_NOTIFY):
                c = ev.xcrossing
                # moving into a child of the same window is not "leaving" it
                if c.detail == NOTIFY_INFERIOR:
                    continue
                out.append(Crossing("enter" if ev.type == ENTER_NOTIFY else "leave",
                                    int(c.window)))
        return out


def process_tree(pid: int) -> set[int]:
    """pid and all its descendants (from /proc), e.g. VMD's launcher script and binary."""
    import os

    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as fh:
                stat = fh.read()
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(ppid, []).append(int(entry))
    out, todo = set(), [pid]
    while todo:
        p = todo.pop()
        if p not in out:
            out.add(p)
            todo.extend(children.get(p, []))
    return out
