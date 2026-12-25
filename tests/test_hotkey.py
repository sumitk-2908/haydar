import ctypes
from ctypes import wintypes
from unittest.mock import Mock

import pytest

from haydar.ui.hotkey import HotkeyListener, windows_chord


def test_hotkey_registration_failure(qapp, monkeypatch):
    monkeypatch.setattr("haydar.ui.hotkey.sys.platform", "win32")
    user = Mock()
    user.RegisterHotKey.return_value = 0
    monkeypatch.setattr(ctypes, "windll", Mock(user32=user), raising=False)
    listener = HotkeyListener("<ctrl>+<space>", Mock())
    assert not listener.start()
    user.RegisterHotKey.assert_called_once_with(None, listener._id, 0x4002, 32)
    listener.stop()
    user.UnregisterHotKey.assert_not_called()


def test_hotkey_dispatch(qapp, monkeypatch):
    monkeypatch.setattr("haydar.ui.hotkey.sys.platform", "win32")
    user = Mock()
    monkeypatch.setattr(ctypes, "windll", Mock(user32=user), raising=False)
    callback = Mock()
    listener = HotkeyListener("<alt>+<shift>+k", callback)
    assert listener.start()
    try:
        msg = wintypes.MSG(message=0x312, wParam=listener._id)
        assert listener.nativeEventFilter(b"windows_dispatcher_MSG", ctypes.addressof(msg))
        callback.assert_called_once_with()
    finally:
        listener.stop()
    user.UnregisterHotKey.assert_called_once_with(None, listener._id)


@pytest.mark.parametrize("value", ["<ctrl>+<missing>", "<ctrl>+<ctrl>+a", "q", "alt+shift"])
def test_invalid_chord(value):
    with pytest.raises(ValueError):
        windows_chord(value)
