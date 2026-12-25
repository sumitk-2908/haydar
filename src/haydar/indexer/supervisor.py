"""Disposable parser processes with a deadline and cooperative parent cancellation."""

import multiprocessing
import os
import subprocess
import time
from contextlib import suppress
from contextvars import ContextVar

cancelled = ContextVar("cancelled", default=lambda: False)
PARSER_SECONDS = 20


def _run(sender, function, args):
    with sender:
        try:
            sender.send((True, function(*args)))
        except Exception as exc:
            sender.send((False, str(exc)[:200]))


def supervise(function, *args, timeout=PARSER_SECONDS):
    ctx = multiprocessing.get_context("spawn")
    receiver, sender = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=_run, args=(sender, function, args), daemon=True)
    deadline = time.monotonic() + timeout
    with receiver, sender:
        worker.start()
        sender.close()
        try:
            while not receiver.poll(0.05):
                if cancelled.get()():
                    raise InterruptedError("cancelled")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Parser deadline exceeded")
            try:
                ok, result = receiver.recv()
            except EOFError as exc:
                raise RuntimeError("Parser stopped unexpectedly") from exc
            if not ok:
                raise ValueError(result)
            return result
        finally:
            worker.join(0.1)
            if worker.is_alive():
                if os.name == "nt":
                    # OCR can have a live Tesseract child when a job is cancelled.
                    with suppress(OSError, subprocess.TimeoutExpired):
                        subprocess.run(
                            [
                                os.path.join(
                                    os.environ["SYSTEMROOT"], "System32", "taskkill.exe"
                                ),
                                "/T",
                                "/F",
                                "/PID",
                                str(worker.pid),
                            ],
                            creationflags=subprocess.CREATE_NO_WINDOW,
                            timeout=1,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                if worker.is_alive():
                    worker.kill()
                worker.join()
            worker.close()
