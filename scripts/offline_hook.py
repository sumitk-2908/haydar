"""PyInstaller runtime hook for the isolated offline test build only."""

import os
import sys

_attempt_log = os.environ["HAYDAR_ATTEMPT_LOG"]


def _audit_socket(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"):
        with open(_attempt_log, "a", encoding="utf8") as stream:
            stream.write(f"{os.getpid()} {event}\n")
        raise PermissionError("Offline verification blocked network access")


sys.addaudithook(_audit_socket)
with open(_attempt_log, "a", encoding="utf8") as _stream:
    _stream.write(f"{os.getpid()} armed\n")
