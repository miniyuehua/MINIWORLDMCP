"""Event-driven model import completion detection (Windows ReadDirectoryChangesW).

Replaces the fixed ``sleep(1.5) + sleep(import_wait_sec=5.0)`` waits in
``importer._finish_ui_import_steps``: watch the game's custom-model directories
for real file-creation/write events, and treat "first relevant event followed by
``quiet_ms`` of silence" as import completion. Falls back to a lightweight
scanner on non-Windows hosts or when pywin32 is unavailable.
"""
from __future__ import annotations

import queue
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .model_tools import ID_PATTERNS, SNOWFLAKE_RE, _watch_dirs, snapshot_model_files

MODEL_EXTS = frozenset((".cm", ".fcm", ".mf", ".fb", ".data", ".zip", ".prefab", ".json", ".txt",
                       ".png", ".mesh", ".importer"))
# FILE_NOTIFY_CHANGE_FILE_NAME | SIZE | LAST_WRITE | CREATION (0x40 not in win32con)
_NOTIFY_FILTER = 0x1 | 0x8 | 0x10 | 0x40
_BUFFER_SIZE = 64 * 1024


@dataclass(frozen=True)
class ImportEvent:
    ts: float
    action: str
    path: str
    name: str


def _action_name(code: int) -> str:
    return {
        1: "created", 2: "deleted", 3: "modified",
        4: "renamed_old", 5: "renamed_new",
    }.get(code, f"action_{code}")


def is_relevant_event(ev: ImportEvent) -> bool:
    """Filter out noisy non-model files; accept model extensions or embedded resource IDs."""
    name = ev.name
    if Path(name).suffix.lower() in MODEL_EXTS:
        return True
    return any(rx.search(name) for rx in ID_PATTERNS) or bool(SNOWFLAKE_RE.search(name))


class ImportEventWatcher:
    """Streams filesystem change events from the game's model directories.

    One daemon thread per directory blocks on ReadDirectoryChangesW (zero polling).
    Events are drained by the caller via ``drain()``. Safe to call ``start()``
    multiple times; ``stop()`` is idempotent.
    """

    def __init__(self, dirs: list[Path] | None = None,
                 sink: Callable[[ImportEvent], None] | None = None):
        self.dirs = list(dirs) if dirs is not None else _watch_dirs()
        self.sink = sink
        self._q: queue.Queue[ImportEvent] = queue.Queue()
        self._handles: list[Any] = []
        self._threads: list[threading.Thread] = []
        self._started = False
        self._stop = threading.Event()
        self._all_events: list[ImportEvent] = []
        self._backend = "win32"
        self._errors: list[str] = []

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def errors(self) -> list[str]:
        return list(self._errors)

    @property
    def events(self) -> list[ImportEvent]:
        return list(self._all_events)

    def start(self) -> ImportEventWatcher:
        if self._started:
            return self
        self._started = True
        try:
            import win32con
            import win32file
        except Exception as e:  # non-Windows / pywin32 missing
            self._backend = "unavailable"
            self._errors.append(str(e))
            return self
        try:
            for d in self.dirs:
                if not d.exists():
                    continue
                h = win32file.CreateFile(
                    str(d), win32con.GENERIC_READ,
                    win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
                    None, win32con.OPEN_EXISTING,
                    win32con.FILE_FLAG_BACKUP_SEMANTICS,
                    None,
                )
                self._handles.append(h)
                t = threading.Thread(target=self._loop, args=(d, h, win32file), daemon=True)
                t.start()
                self._threads.append(t)
        except Exception as e:
            self._errors.append(str(e))
        if not self._threads:
            self._backend = "unavailable"
        return self

    def _emit(self, ev: ImportEvent) -> None:
        self._all_events.append(ev)
        self._q.put(ev)
        if self.sink is not None:
            try:
                self.sink(ev)
            except Exception:
                pass

    def _loop(self, root: Path, handle: Any, win32file: Any) -> None:
        # Synchronous blocking ReadDirectoryChangesW (releases GIL): stable under
        # pywin32 and delivers events immediately with zero polling.
        while not self._stop.is_set():
            try:
                changes = win32file.ReadDirectoryChangesW(
                    handle, _BUFFER_SIZE, True, _NOTIFY_FILTER, None
                )
            except Exception as e:
                if not self._stop.is_set():
                    self._errors.append(f"{root.name}: {e}")
                return
            if not changes:
                if self._stop.is_set():
                    return
                continue
            for action, name in changes:
                if name:
                    self._emit(ImportEvent(time.time(), _action_name(action), str(root / name), name))

    def drain(self) -> list[ImportEvent]:
        out: list[ImportEvent] = []
        while True:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                break
        return out

    def stop(self) -> None:
        if not self._started:
            return
        self._stop.set()
        # Cancel pending blocking reads; do not CloseHandle while a worker thread
        # may still be inside ReadDirectoryChangesW (avoids use-after-free crashes).
        # Handles are reclaimed by the OS on process exit; use a singleton watcher.
        try:
            import win32file
            for h in self._handles:
                try:
                    win32file.CancelIo(h)
                except Exception:
                    pass
        except Exception:
            pass
        self._started = False

    def __enter__(self) -> ImportEventWatcher:
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()


def wait_first_event(
    watcher: ImportEventWatcher | None = None,
    timeout_ms: int = 1500,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wait until the first relevant file event arrives (or timeout).

    Used right after ``fill_file_dialog`` to replace the unconditional
    ``time.sleep(1.5)``: as soon as the game starts writing imported assets,
    the pipeline advances immediately.
    """
    if watcher is None or watcher.backend == "unavailable":
        return {"triggered": False, "backend": "unavailable", "first_event_ms": None,
                "elapsed_ms": 0.0, "event_count": 0}
    t0 = clock()
    seen: list[tuple[float, ImportEvent]] = []
    while True:
        now_ms = (clock() - t0) * 1000.0
        for ev in watcher.drain():
            if is_relevant_event(ev):
                seen.append((now_ms, ev))
        if seen:
            return {"triggered": True, "backend": watcher.backend,
                    "first_event_ms": round(seen[0][0], 1),
                    "elapsed_ms": round(seen[0][0], 1), "event_count": len(seen),
                    "events": [{"action": e.action, "name": e.name, "at_ms": round(at, 1)}
                               for at, e in seen[:20]]}
        if now_ms >= timeout_ms:
            return {"triggered": False, "backend": watcher.backend,
                    "first_event_ms": None, "elapsed_ms": round(now_ms, 1),
                    "event_count": 0, "events": []}
        sleep_fn(min(0.02, max(0.001, (timeout_ms - now_ms) / 1000.0)))


_GLOBAL_WATCHER: ImportEventWatcher | None = None


def get_watcher() -> ImportEventWatcher:
    """Process-wide singleton watcher: fixed handle count, no repeated setup."""
    global _GLOBAL_WATCHER
    if _GLOBAL_WATCHER is None or _GLOBAL_WATCHER.backend == "unavailable":
        _GLOBAL_WATCHER = ImportEventWatcher().start()
    return _GLOBAL_WATCHER


def reset_watcher() -> None:
    """For tests: drop the singleton reference (daemon threads exit on process end)."""
    global _GLOBAL_WATCHER
    if _GLOBAL_WATCHER is not None:
        _GLOBAL_WATCHER.stop()
    _GLOBAL_WATCHER = None


def wait_for_import(
    before_snap: dict[str, tuple[float, int]],
    watcher: ImportEventWatcher | None = None,
    timeout_ms: int = 12000,
    quiet_ms: int = 400,
    clock: Callable[[], float] = time.monotonic,
    snap_fn: Callable[[], dict[str, tuple[float, int]]] = snapshot_model_files,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wait for model-file events and quiet down; return changed files + timing.

    ``triggered`` is True as soon as at least one relevant file event arrived and
    no further relevant event occurred for ``quiet_ms``. On timeout it returns
    ``triggered=False`` with whatever events were seen so the caller can still
    do a final snapshot diff (graceful degradation, never worse than the old
    fixed wait).
    """
    t0 = clock()
    first_ms: float | None = None
    last_ms: float | None = None
    seen: list[tuple[float, ImportEvent]] = []

    while True:
        now_ms = (clock() - t0) * 1000.0
        batch = watcher.drain() if watcher is not None else []
        for ev in batch:
            if not is_relevant_event(ev):
                continue
            seen.append((now_ms, ev))
            if first_ms is None:
                first_ms = now_ms
            last_ms = now_ms
        if first_ms is not None and last_ms is not None and (now_ms - last_ms) >= quiet_ms:
            triggered = True
            break
        if now_ms >= timeout_ms:
            triggered = False
            break
        sleep_fn(min(0.02, max(0.001, (timeout_ms - now_ms) / 1000.0)))

    ts_snap = clock()
    after = snap_fn()
    snap_ms = round((clock() - ts_snap) * 1000.0, 1)
    changed = sorted(
        [p for p, meta in after.items() if p not in before_snap or meta != before_snap[p]],
        key=lambda p: after[p][0], reverse=True,
    )
    return {
        "triggered": triggered,
        "backend": watcher.backend if watcher is not None else "none",
        "first_event_ms": round(first_ms, 1) if first_ms is not None else None,
        "quiet_ms": round((clock() - t0) * 1000.0, 1) if triggered else None,
        "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        "event_count": len(seen),
        "events": [{"action": e.action, "name": e.name, "at_ms": round(at_ms, 1)}
                   for at_ms, e in seen[:30]],
        "changed_files": changed[:40],
        "after_snap": after,
        "snapshot_ms": snap_ms,
    }
