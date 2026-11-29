"""Discover pending terminal callbacks across services sharing the same session directory."""

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Callable

from blackhole_agent.file_guard import try_file_guard

_MAX_SENDERS = 4


class CallbackOutbox:
    """Marker times are wakeup hints. The sender rechecks the session receipt under its delivery lease."""

    def __init__(self, sessions: Path, send: Callable[[str], None]):
        self.directory = sessions / ".notify-pending"
        self.send = send
        self._changed = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._watch = False
        self._closed = False

    def mark(self, session_id: str) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            (self.directory / f"{session_id}.pending").touch(exist_ok=False)
        except FileExistsError:
            pass

    def reschedule(self, session_id: str, due: float | None) -> None:
        """Update the wakeup hint under the same record lock as the delivery decision."""
        marker = self.directory / f"{session_id}.pending"
        if due is None:
            marker.unlink(missing_ok=True)
        else:
            now = time.time()
            # Filesystems have different timestamp ranges. The receipt retains the full deadline.
            os.utime(marker, (now, min(due, now + 86400)))

    def wake(self, *, watch: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            self._watch |= watch
            self._changed.set()
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="session-outbox")
                self._thread.start()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._changed.set()
            thread = self._thread
        if thread is not None:
            thread.join()

    def _run(self) -> None:
        with ThreadPoolExecutor(max_workers=_MAX_SENDERS, thread_name_prefix="session-notify") as pool:
            active = set()
            while True:
                self._changed.clear()
                markers = list(self.directory.glob("*.pending"))
                with self._lock:
                    if self._closed or not (markers or self._watch or self._changed.is_set()):
                        self._thread = None
                        return
                active = {task for task in active if not task.done()}
                wait = 0.5  # Discover work left by peers, including a process that exited before its wakeup.
                for marker in markers:
                    if len(active) >= _MAX_SENDERS:
                        break
                    try:
                        remaining = marker.stat().st_mtime - time.time()
                        if remaining > 0:
                            wait = min(wait, remaining)
                            continue
                        lease = try_file_guard(self.directory.parent / f"{marker.stem}.delivery")
                    except FileNotFoundError:
                        continue  # Another sender finished it.
                    except OSError:
                        logging.getLogger(__name__).exception("Could not open pending callback %s", marker.stem)
                        continue
                    if lease is not None:
                        try:
                            task = pool.submit(self._attempt, marker, lease)
                        except RuntimeError:
                            lease.close()
                            raise
                        task.add_done_callback(lambda _: self._changed.set())
                        active.add(task)
                self._changed.wait(wait)

    def _attempt(self, marker: Path, lease: ExitStack) -> None:
        with lease:
            try:
                self.send(marker.stem)
            except Exception:
                logging.getLogger(__name__).exception("Could not checkpoint callback %s", marker.stem)
                if marker.exists():
                    self.reschedule(marker.stem, time.time() + 1)
