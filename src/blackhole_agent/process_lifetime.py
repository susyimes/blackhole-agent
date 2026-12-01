"""Inspect process lifetimes and guard ownership of Unbound mission turns."""

import os
import re
import subprocess
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Iterator

from blackhole_agent.file_guard import try_file_guard


def _windows_start_time(pid: int) -> float | None:
    import _winapi
    import ctypes

    try:
        handle = _winapi.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    except OSError as error:
        if error.winerror == 87:  # ERROR_INVALID_PARAMETER for a missing PID
            return None
        raise
    try:
        if _winapi.GetExitCodeProcess(handle) != _winapi.STILL_ACTIVE:
            return None
        times = [ctypes.c_uint64() for _ in range(4)]  # creation, exit, kernel, user FILETIMEs
        query = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessTimes
        if not query(ctypes.c_void_p(handle), *(ctypes.byref(value) for value in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (times[0].value - 116444736000000000) / 10_000_000  # 1601 to Unix epoch
    finally:
        _winapi.CloseHandle(handle)


def pid_is_running(pid: int) -> bool:
    if pid < 1:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _windows_start_time(pid) is not None
    try:
        os.kill(pid, 0)
    except OverflowError as error:
        raise ValueError(f"PID {pid} is outside the platform range") from error
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def process_started_after(pid: int, recorded_at: float) -> bool:
    if os.name == "nt":
        birth = _windows_start_time(pid)
    else:
        # POSIX etime is [[days-]hours:]minutes:seconds, truncated to a second.
        before = time.time()
        try:
            result = subprocess.run(["ps", "-p", str(pid), "-o", "etime="], capture_output=True, timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"Timed out inspecting PID {pid}") from exc
        parts = re.fullmatch(rb"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)", result.stdout.strip())
        if result.returncode or not parts:
            raise OSError(f"Unable to read elapsed time for PID {pid}")
        days, hours, minutes, seconds = (int(part or 0) for part in parts.groups())
        birth = before - (((days * 24 + hours) * 60 + minutes) * 60 + seconds + 1)
    # Legacy PID lock mtimes can have two-second filesystem resolution.
    return birth is not None and birth > recorded_at + 2


class MissionTurnBusy(RuntimeError):
    exit_code = 75

    def __init__(self, state_path: Path) -> None:
        super().__init__(f"Another Unbound turn owns this mission: {state_path.with_name('turn.lock')}")


def _clear_previous_turn(marker: Path, prepared: Path, state_path: Path) -> None:
    try:
        with marker.open("rb") as previous:
            info = os.fstat(previous.fileno())
            raw = previous.read(32).strip()
    except FileNotFoundError:
        if marker.is_symlink() and marker.readlink() == Path(prepared.name):
            marker.unlink(missing_ok=True)
        return
    # The guard is ours. A hard link to our format's prepared file proves its owner left,
    # even if the PID was immediately recycled or its new occupant cannot be inspected.
    if not (info.st_ino and prepared.exists() and os.path.samestat(info, prepared.stat())):
        if not raw:  # A legacy controller may be between exclusive creation and its first write.
            raise MissionTurnBusy(state_path)
        pid = int(raw) if raw.isdigit() else 0
        if info.st_size > 32 or not 0 < pid <= 0xFFFFFFFF:
            raise ValueError(f"Invalid turn owner PID in {marker}")
        try:
            live_owner = pid_is_running(pid) and not process_started_after(pid, info.st_mtime)
        except OSError:  # An inaccessible process cannot be positively identified as a former owner.
            live_owner = True
        if live_owner:
            raise MissionTurnBusy(state_path)
    # A legacy process need not acquire the guard. Recheck what is on disk after the PID lookup.
    try:
        current = marker.stat()
    except FileNotFoundError:
        return
    if not os.path.samestat(current, info) or (current.st_mtime_ns, current.st_size) != (info.st_mtime_ns, info.st_size):
        raise MissionTurnBusy(state_path)
    marker.unlink(missing_ok=True)


def _publish_turn_marker(draft: Path, marker: Path) -> None:
    """Publish the complete PID without replacing a competing legacy owner."""
    try:
        os.link(draft, marker)
    except FileExistsError:
        raise
    except OSError:
        if os.name == "nt":
            draft.rename(marker)  # Windows rename refuses an existing destination.
        else:
            marker.symlink_to(draft.name)


@contextmanager
def mission_turn_lock(state_path: Path) -> Iterator[None]:
    """Hold a stable OS lock for the turn. Older controllers can still read the PID marker."""
    marker = state_path.with_name("turn.lock")
    lease = try_file_guard(marker)
    if lease is None:
        raise MissionTurnBusy(state_path)
    with lease:
        draft = marker.with_name("turn.lock.next")
        _clear_previous_turn(marker, draft, state_path)
        owner = f"{os.getpid()}\n".encode("ascii")
        draft.unlink(missing_ok=True)
        try:
            with draft.open("xb") as stream:
                stream.write(owner)
                written = os.fstat(stream.fileno())
            try:
                _publish_turn_marker(draft, marker)
            except FileExistsError as error:
                raise MissionTurnBusy(state_path) from error
            try:
                yield
            finally:
                with suppress(FileNotFoundError):
                    with marker.open("rb") as current:
                        owned = os.path.samestat(os.fstat(current.fileno()), written) and current.read(32) == owner
                    if owned:
                        marker.unlink()
        finally:
            draft.unlink(missing_ok=True)
