"""Register a system shortcut on the GUI thread and receive WM_HOTKEY via Qt."""

import ctypes
import itertools
import logging
import sys
from collections.abc import Callable
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication

logger = logging.getLogger(__name__)
_ids = itertools.cycle(range(0x4000, 0xC000))


def windows_chord(value: str) -> tuple[int, int]:
    *mods, key = [part.strip("<>").lower() for part in value.split("+")]
    flags = {"alt": 1, "ctrl": 2, "shift": 4, "cmd": 8}
    keys = {"space": 32, "tab": 9, "enter": 13, "esc": 27,
            **{f"f{i}": 111 + i for i in range(1, 13)}}
    if not mods or len(set(mods)) != len(mods) or any(m not in flags for m in mods):
        raise ValueError("Use a modifier and one key.")
    if len(key) == 1 and key.isascii() and key.isalnum():
        code = ord(key.upper())
    elif key in keys:
        code = keys[key]
    else:
        raise ValueError("Unsupported hotkey.")
    return sum(flags[m] for m in mods) | 0x4000, code  # MOD_NOREPEAT


class HotkeyListener(QAbstractNativeEventFilter):
    def __init__(self, hotkey: str, callback: Callable):
        super().__init__()
        self.hotkey = hotkey
        self.callback = callback
        self._id = next(_ids)
        self._registered = False
        self._listener = None

    def start(self) -> bool:
        if self._registered:
            return True
        try:
            if sys.platform == "win32":
                modifiers, key = windows_chord(self.hotkey)
                app = QCoreApplication.instance()
                if app is None or not ctypes.windll.user32.RegisterHotKey(None, self._id, modifiers, key):
                    raise RuntimeError("Shortcut unavailable")
                app.installNativeEventFilter(self)
            else:
                from pynput.keyboard import GlobalHotKeys

                self._listener = GlobalHotKeys({self.hotkey: self.callback})
                self._listener.start()
            self._registered = True
            return True
        except Exception:
            logger.exception("Failed to start hotkey listener")
            return False

    def nativeEventFilter(self, event_type, message):  # noqa: N802
        if event_type in (b"windows_dispatcher_MSG", b"windows_generic_MSG"):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0312 and msg.wParam == self._id:
                self.callback()
                return True
        return False

    def stop(self):
        if not self._registered:
            return
        self._registered = False
        if self._listener is not None:
            self._listener.stop()
        else:
            QCoreApplication.instance().removeNativeEventFilter(self)
            ctypes.windll.user32.UnregisterHotKey(None, self._id)
