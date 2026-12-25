"""Single-instance desktop lock backed by ``QLocalServer`` / ``QLocalSocket``.

Scopes the server name to the resolved ``HAYDAR_DIR`` so isolated profiles
(tests, packaged startup probes) never collide with a running desktop instance.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

_ACTIVATE_PAYLOAD = b"ACTIVATE\n"


def server_name_for_dir(haydar_dir: Path | str) -> str:
    """Return a stable, OS-safe IPC name unique to ``haydar_dir``."""
    normalized = os.path.normcase(os.path.abspath(str(haydar_dir)))
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"haydar-instance-{digest}"


class SingleInstanceGuard(QObject):
    """Ensure one Haydar GUI runs per data directory and forward re-launches."""

    activation_requested = Signal()

    def __init__(self, server_name: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.server_name = server_name
        self._server: QLocalServer | None = None

    def try_notify_existing(self, timeout_ms: int = 400, *, confirm: bool = False) -> bool:
        """Send an activation ping if an instance is already listening."""
        socket = QLocalSocket(self)
        socket.connectToServer(self.server_name)
        if not socket.waitForConnected(timeout_ms):
            return False
        socket.write(_ACTIVATE_PAYLOAD)
        socket.flush()
        # Keep the pipe alive until the startup event loop accepts the ping.
        if socket.bytesToWrite():
            socket.waitForBytesWritten(timeout_ms)
        if confirm:
            if not socket.bytesAvailable():
                socket.waitForReadyRead(timeout_ms)
            if socket.readAll().data() != b"OK":
                socket.abort()
                return False
        socket.disconnectFromServer()
        return True

    def acquire(self) -> bool:
        """Claim ownership; returns ``False`` if another live instance owns it."""
        if self.try_notify_existing():
            return False

        # Clean up any stale socket left behind after a hard crash.
        QLocalServer.removeServer(self.server_name)
        server = QLocalServer(self)
        # A peer can connect during listen(), before the controller is wired.
        server.newConnection.connect(self._on_new_connection, Qt.QueuedConnection)
        if not server.listen(self.server_name):
            # Another process may have won the race.
            if self.try_notify_existing():
                return False
            raise RuntimeError(f"Cannot start Haydar activation server: {server.errorString()}")
        self._server = server
        return True

    @property
    def is_owner(self) -> bool:
        return self._server is not None and self._server.isListening()

    def _on_new_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                continue
            if not socket.bytesAvailable():
                socket.waitForReadyRead(200)
            payload = socket.readAll().data()
            if b"ACTIVATE" in payload:
                self.activation_requested.emit()
                socket.write(b"OK")
                socket.flush()
                if socket.bytesToWrite():
                    socket.waitForBytesWritten(100)
            socket.disconnectFromServer()
            socket.deleteLater()

    def release(self) -> None:
        """Stop listening and remove the IPC endpoint cleanly."""
        if self._server is not None:
            self._server.close()
            self._server.deleteLater()
            self._server = None
            QLocalServer.removeServer(self.server_name)
