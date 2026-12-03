"""Limit in-flight tool execution within each process and across replicas serving one root."""

from __future__ import annotations

import os
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from blackhole_agent.file_guard import file_guard, try_file_guard

MAX_INFLIGHT_ENV = "BLACKHOLE_MAX_INFLIGHT"
DEFAULT_MAX_INFLIGHT = 8
MIN_MAX_INFLIGHT = 1
MAX_MAX_INFLIGHT = 1024
RETRY_AFTER_SECONDS = 1
ADMISSION_VIOLATION = "admission_limited"


class AdmissionError(Exception):
    status = 503
    violation = "admission_store_unavailable"

    def payload(self) -> dict[str, object]:
        return {"violation": self.violation}


class AdmissionLimited(AdmissionError):
    """Temporary refusal before a tool has acquired an execution slot."""

    status = 429
    violation = ADMISSION_VIOLATION

    def __init__(self, max_inflight: int, inflight: int, *, draining: bool = False) -> None:
        self.max_inflight = int(max_inflight)
        self.inflight = int(inflight)
        if draining:
            self.violation = "admission_draining"
            super().__init__("tool admission is paused for maintenance")
        else:
            super().__init__(f"too many in-flight tool executions ({self.inflight}/{self.max_inflight})")

    def payload(self) -> dict[str, object]:
        return {
            "violation": self.violation,
            "inflight": self.inflight,
            "max_inflight": self.max_inflight,
            "retry_after": RETRY_AFTER_SECONDS,
        }


def parse_max_inflight(raw: str | None) -> int:
    """Return a host-safe cap; invalid values fall back to the default."""

    text = str(raw or "").strip()
    if not text.isdigit():
        return DEFAULT_MAX_INFLIGHT
    value = int(text)
    if value < MIN_MAX_INFLIGHT or value > MAX_MAX_INFLIGHT:
        return DEFAULT_MAX_INFLIGHT
    return value


def _shared_slots(
    root: Path, requested: int, owner: ExitStack | None = None, *, local_inflight: int = 0, drain: bool | None = None,
) -> tuple[int, int, bool]:
    """Observe occupancy, change the drain setting or reserve a slot under one index lock.

    Each lease name carries its owner's ceiling. A rolling configuration
    change must respect every active owner's limit until that work finishes.
    Only index holders open lease files, so a vacant one can be unlinked here.
    """
    directory = Path(root) / ".blackhole-agent" / "invocation-slots"
    try:
        if owner is None and not drain:
            try:
                directory.stat()
            except FileNotFoundError:
                return 0, requested, False
        else:
            directory.mkdir(parents=True, exist_ok=True)
        with file_guard(directory / "index", timeout=5):
            used, ceiling = 0, requested
            entries = list(directory.iterdir())
            for path in entries:
                if not path.name.endswith(".slot.guard"):
                    continue
                vacant = try_file_guard(path.with_suffix(""))
                if vacant is None:
                    used += 1
                    ceiling = min(ceiling, int(path.name.partition(".")[0]))
                else:
                    vacant.close()
                    path.unlink()
            marker = directory / "draining"
            draining = marker in entries
            if drain is not None and drain != draining:
                if drain:
                    marker.touch(exist_ok=False)
                else:
                    marker.unlink()
                draining = drain
            if owner is not None:
                if draining:
                    raise AdmissionLimited(ceiling, used, draining=True)
                if local_inflight >= requested:
                    raise AdmissionLimited(requested, local_inflight)
                if used >= ceiling:
                    raise AdmissionLimited(ceiling, used)
                owner.enter_context(file_guard(directory / f"{requested}.{uuid4().hex}.slot", timeout=0))
            return used, ceiling, draining
    except (OSError, ValueError) as exc:
        raise AdmissionError("admission_store_unavailable") from exc


class AdmissionSequence:
    """A single owner's slot, optionally reserved before entry on the worker thread."""

    def __init__(self, limiter: AdmissionLimiter, root: Path) -> None:
        self.root = Path(root).resolve()
        self._limiter = limiter
        self._lease: ExitStack | None = None

    def reserve(self) -> None:
        """May be called before handing the sequence to its worker."""
        if self._lease is None:
            lease = ExitStack()
            lease.enter_context(self._limiter._slot(self.root))
            self._lease = lease

    def close(self) -> None:
        if self._lease is not None:
            self._lease.close()
            self._lease = None

    def __enter__(self) -> None:
        local = self._limiter._local
        self._previous = getattr(local, "sequence", None)
        local.sequence = self

    def __exit__(self, *_exc_info: object) -> None:
        self._limiter._local.sequence = self._previous
        self.close()


class AdmissionLimiter:
    """Thread-safe counting semaphore that never queues: full means refuse."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight = 0
        self._configured: int | None = None
        self._local = threading.local()

    def configure(self, max_inflight: int | None) -> None:
        """Pin the cap (or clear the pin so the process env is read)."""

        with self._lock:
            if max_inflight is None:
                self._configured = None
                return
            self._configured = parse_max_inflight(str(int(max_inflight)))

    def max_inflight(self) -> int:
        configured = self._configured
        if configured is not None:
            return configured
        return parse_max_inflight(os.environ.get(MAX_INFLIGHT_ENV))

    def snapshot(self, root: Path | None = None) -> dict[str, int]:
        with self._lock:
            count, cap = self._inflight, self.max_inflight()
        if root is not None:
            count, cap, _ = _shared_slots(root, cap)
        return {"inflight": count, "max_inflight": cap}

    def root_status(self, root: Path, *, drain: bool | None = None) -> dict[str, int | str]:
        """Return shared occupancy and optionally set the root's persistent maintenance state."""
        used, ceiling, draining = _shared_slots(root, self.max_inflight(), drain=drain)
        state = "open"
        if draining:
            state = "draining" if used else "drained"
        return {"inflight": used, "max_inflight": ceiling, "admission_state": state}

    def acquire(self) -> None:
        self._reserve(None, None)

    def _reserve(self, root: Path | None, owner: ExitStack | None) -> None:
        with self._lock:
            cap = self.max_inflight()
            if root is not None:
                _shared_slots(root, cap, owner, local_inflight=self._inflight)
            elif self._inflight >= cap:
                raise AdmissionLimited(cap, self._inflight)
            self._inflight += 1

    def release(self) -> None:
        with self._lock:
            if self._inflight > 0:
                self._inflight -= 1

    def reset(self) -> None:
        """Drop in-flight accounting. Tests only; live servers never call this."""

        with self._lock:
            self._inflight = 0
            self._configured = None

    @contextmanager
    def _slot(self, root: Path | None) -> Iterator[None]:
        with ExitStack() as owner:
            self._reserve(root, owner)
            try:
                yield
            finally:
                self.release()

    def sequence(self, root: Path) -> AdmissionSequence:
        """Lazy by default so planning alone takes no slot."""
        return AdmissionSequence(self, root)

    @contextmanager
    def slot(self, root: Path | None = None) -> Iterator[None]:
        sequence = getattr(self._local, "sequence", None)
        if sequence is None or root is None or Path(root).resolve() != sequence.root:
            with self._slot(root):
                yield
            return
        sequence.reserve()
        # An overlapping nested tool still needs its own slot.
        self._local.sequence = None
        try:
            yield
        finally:
            self._local.sequence = sequence


ADMISSION = AdmissionLimiter()
