"""Task management for HumanexBot v5.0 — Orbita Phase 2, workstream W5.

Qt-free, stdlib-only task queue / history / pause control so it can be
unit-tested without the GUI, Playwright or a browser. The GUI (AppGUI)
and the worker (AutomationWorker) share one TaskQueue instance: the GUI
owns it, the worker is handed it at Start.

Design notes
------------
* A "task" is one automation run: one website (or target domain),
  optional search keywords, a visit type and a browser count. The
  worker registers exactly one TaskRecord per run from its config.
* Duplicate execution is prevented twice: TaskQueue refuses to enqueue
  a task whose (website, keywords, visit type) key is already queued,
  running, paused or retrying, and the worker's own run is the only
  task that can be RUNNING (the lifecycle + start guards already
  enforce a single live pool).
* Pause is cooperative and safe: PauseController only gates the
  *launch* of new slots / profiles (the slot-pool wait loop). Browsers
  already open finish their current visit; nothing is killed
  mid-visit and no new browser opens while paused. Stop always wins
  over pause — the gate exits as soon as the run is no longer active.
* History is bounded (default 200 records) so a long session cannot
  grow memory without limit. Per-task logs are bounded too (200 lines).
* No real credentials, proxies or browsers are touched here — the
  queue stores only the website/keywords/config summary the user
  already typed into the GUI.
"""

import asyncio
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Deque, Dict, List, Optional, Tuple

# Task statuses. 'retrying' is a transient marker used while a failed
# task is being re-queued; the stored status becomes 'queued'.
STATUS_QUEUED = 'queued'
STATUS_RUNNING = 'running'
STATUS_PAUSED = 'paused'
STATUS_COMPLETED = 'completed'
STATUS_FAILED = 'failed'
STATUS_STOPPED = 'stopped'
STATUS_RETRYING = 'retrying'

ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING, STATUS_PAUSED, STATUS_RETRYING)
TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_FAILED, STATUS_STOPPED)

MAX_HISTORY_RECORDS = 200
MAX_TASK_LOG_LINES = 200
DEFAULT_MAX_RETRIES = 3


def _now_iso() -> str:
    """UTC timestamp string for a task record."""
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def task_key(website: str, keywords: Tuple[str, ...], visit_type: str) -> Tuple[str, Tuple[str, ...], str]:
    """Identity of a task for duplicate detection.

    Keywords are normalised (stripped, lower-cased, sorted) so
    "Wordle" and "wordle " count as the same task; the website is
    lower-cased and stripped. The visit type matters — the same URL
    as a direct visit and as a search visit are different tasks.
    """
    site = (website or '').strip().lower()
    words = tuple(sorted(w.strip().lower() for w in (keywords or ()) if w and w.strip()))
    return (site, words, (visit_type or 'direct').strip().lower())


@dataclass
class TaskRecord:
    """One automation task (one run) and its execution history."""

    website: str
    keywords: Tuple[str, ...] = ()
    visit_type: str = 'direct'
    browser_count: int = 1
    max_retries: int = DEFAULT_MAX_RETRIES
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    name: str = ''
    status: str = STATUS_QUEUED
    attempts: int = 0          # runs started for this record
    retries: int = 0           # manual retries after a failure
    created_at: str = field(default_factory=_now_iso)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    progress_done: int = 0
    progress_total: int = 0
    current_browser: str = ''  # e.g. 'Browser 2'
    current_target: str = ''   # URL / domain currently being visited
    error: str = ''            # last failure, human-readable, no secrets
    error_history: List[str] = field(default_factory=list)
    log: Deque[str] = field(default_factory=lambda: deque(maxlen=MAX_TASK_LOG_LINES))
    config: Dict = field(default_factory=dict)  # config snapshot, for retry

    def __post_init__(self):
        if not self.name:
            label = self.website or '(no website)'
            self.name = f'{self.visit_type} — {label}'
        if self.browser_count < 1:
            self.browser_count = 1
        if self.max_retries < 0:
            self.max_retries = 0

    @property
    def key(self) -> Tuple[str, Tuple[str, ...], str]:
        return task_key(self.website, self.keywords, self.visit_type)

    def to_summary(self) -> Dict:
        """Plain dict for the GUI table / dashboard counters."""
        return {
            'id': self.id,
            'name': self.name,
            'website': self.website,
            'keywords': list(self.keywords),
            'visit_type': self.visit_type,
            'browser_count': self.browser_count,
            'status': self.status,
            'attempts': self.attempts,
            'retries': self.retries,
            'max_retries': self.max_retries,
            'created_at': self.created_at,
            'started_at': self.started_at,
            'finished_at': self.finished_at,
            'progress_done': self.progress_done,
            'progress_total': self.progress_total,
            'current_browser': self.current_browser,
            'current_target': self.current_target,
            'error': self.error,
        }


class PauseController:
    """Thread-safe pause gate shared by the GUI thread and the worker loop.

    The GUI calls request_pause()/request_resume(); the worker's async
    code awaits wait_if_paused() at points where starting new work is
    safe to defer (the slot-pool wait loop). A paused run keeps its
    open browsers; only new launches wait. Stop always wins: pass an
    ``is_stopped`` callable and the wait exits immediately when the
    run is over, so a paused run can never hang Stop.
    """

    def __init__(self):
        self._paused = threading.Event()
        self._pause_started_at: Optional[float] = None

    def request_pause(self) -> bool:
        """Pause new launches. Returns False if already paused."""
        if self._paused.is_set():
            return False
        self._paused.set()
        self._pause_started_at = time.monotonic()
        return True

    def request_resume(self) -> bool:
        """Resume new launches. Returns False if not paused."""
        if not self._paused.is_set():
            return False
        self._paused.clear()
        self._pause_started_at = None
        return True

    @property
    def is_paused(self) -> bool:
        return self._paused.is_set()

    @property
    def paused_seconds(self) -> float:
        """How long the current pause has lasted (0 when not paused)."""
        if self._pause_started_at is None:
            return 0.0
        return time.monotonic() - self._pause_started_at

    async def wait_if_paused(self, is_stopped: Optional[Callable[[], bool]] = None) -> None:
        """Wait out a pause in small slices; exit early on Stop.

        Polls every 0.25 s so an instant Stop is never delayed more
        than a quarter of a second. Returns immediately when not
        paused.
        """
        while self._paused.is_set():
            if is_stopped is not None:
                try:
                    if is_stopped():
                        return
                except Exception:
                    return
            await asyncio.sleep(0.25)


class TaskQueue:
    """Thread-safe queue + history for automation tasks.

    All public methods take the internal lock, so the GUI thread and
    the worker thread can share one instance safely. History keeps
    every terminal record (bounded); the live queue is the set of
    records that are queued / running / paused / retrying.
    """

    def __init__(self, max_history: int = MAX_HISTORY_RECORDS):
        self._lock = threading.RLock()
        self._records: Dict[str, TaskRecord] = {}
        self._order: Deque[str] = deque()  # record ids, enqueue order
        self._history: Deque[TaskRecord] = deque(maxlen=max_history)
        self._pause = PauseController()

    # -- pause (delegates to the shared controller) -------------------
    @property
    def pause_controller(self) -> PauseController:
        return self._pause

    # -- enqueue / dequeue ---------------------------------------------
    def enqueue(self, record: TaskRecord) -> Tuple[bool, str]:
        """Add a task. Refuses exact duplicates that are still active.

        Returns (True, task id) on success, (False, reason) when an
        identical task is already queued / running / paused / retrying.
        A terminal (completed / failed / stopped) record with the same
        key does NOT block a fresh enqueue — re-running a finished
        task is legitimate.
        """
        with self._lock:
            for existing in self._records.values():
                if existing.key == record.key and existing.status in ACTIVE_STATUSES:
                    return False, (
                        f"Duplicate task — '{existing.name}' is already "
                        f"{existing.status}; finish or stop it first."
                    )
            record.status = STATUS_QUEUED
            self._records[record.id] = record
            self._order.append(record.id)
            return True, record.id

    def dequeue_next(self) -> Optional[TaskRecord]:
        """Take the oldest queued task and mark it running, or None."""
        with self._lock:
            for task_id in list(self._order):
                record = self._records.get(task_id)
                if record is not None and record.status == STATUS_QUEUED:
                    record.status = STATUS_RUNNING
                    record.attempts += 1
                    record.started_at = _now_iso()
                    record.finished_at = None
                    return record
            return None

    def start_task(self, task_id: str) -> Optional[TaskRecord]:
        """Mark one queued task running (a specific id, not the oldest).

        Used by the worker when it (re)starts the run for a task that
        was queued earlier (e.g. a retried task) — dequeue_next would
        take the oldest queued record instead, which may be a different
        task. Returns the record, or None when it is not queued.
        """
        with self._lock:
            record = self._records.get(task_id)
            if record is None or record.status != STATUS_QUEUED:
                return None
            record.status = STATUS_RUNNING
            record.attempts += 1
            record.started_at = _now_iso()
            record.finished_at = None
            return record

    def get(self, task_id: str) -> Optional[TaskRecord]:
        with self._lock:
            return self._records.get(task_id)

    def queued_tasks(self) -> List[TaskRecord]:
        with self._lock:
            return [self._records[tid] for tid in self._order
                    if tid in self._records
                    and self._records[tid].status == STATUS_QUEUED]

    def active_tasks(self) -> List[TaskRecord]:
        with self._lock:
            return [r for r in self._records.values() if r.status in ACTIVE_STATUSES]

    def current_task(self) -> Optional[TaskRecord]:
        """The running (or paused) task, if any — at most one can run."""
        with self._lock:
            for record in self._records.values():
                if record.status in (STATUS_RUNNING, STATUS_PAUSED):
                    return record
            return None

    # -- state transitions ---------------------------------------------
    def _finish(self, record: TaskRecord, status: str, error: str = '') -> bool:
        record.status = status
        record.finished_at = _now_iso()
        if error:
            record.error = error
            record.error_history.append(error)
        self._history.append(record)
        return True

    def mark_completed(self, task_id: str) -> bool:
        with self._lock:
            record = self._records.get(task_id)
            if record is None or record.status not in (STATUS_RUNNING, STATUS_PAUSED):
                return False
            return self._finish(record, STATUS_COMPLETED)

    def mark_failed(self, task_id: str, error: str = '') -> bool:
        """Mark a running/paused task failed and record the error."""
        with self._lock:
            record = self._records.get(task_id)
            if record is None or record.status not in (STATUS_RUNNING, STATUS_PAUSED):
                return False
            return self._finish(record, STATUS_FAILED, error)

    def mark_stopped(self, task_id: str) -> bool:
        with self._lock:
            record = self._records.get(task_id)
            if record is None or record.status not in (STATUS_RUNNING, STATUS_PAUSED):
                return False
            return self._finish(record, STATUS_STOPPED)

    def pause_task(self, task_id: str) -> Tuple[bool, str]:
        """Pause one task (and the shared launch gate)."""
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return False, 'Task not found.'
            if record.status != STATUS_RUNNING:
                return False, f"Cannot pause — task is {record.status}."
            record.status = STATUS_PAUSED
            self._pause.request_pause()
            return True, record.id

    def resume_task(self, task_id: str) -> Tuple[bool, str]:
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return False, 'Task not found.'
            if record.status != STATUS_PAUSED:
                return False, f"Cannot resume — task is {record.status}."
            record.status = STATUS_RUNNING
            self._pause.request_resume()
            return True, record.id

    def pause_all(self) -> int:
        """Pause the launch gate and every running task. Returns count."""
        with self._lock:
            self._pause.request_pause()
            count = 0
            for record in self._records.values():
                if record.status == STATUS_RUNNING:
                    record.status = STATUS_PAUSED
                    count += 1
            return count

    def resume_all(self) -> int:
        with self._lock:
            self._pause.request_resume()
            count = 0
            for record in self._records.values():
                if record.status == STATUS_PAUSED:
                    record.status = STATUS_RUNNING
                    count += 1
            return count

    def retry_task(self, task_id: str) -> Tuple[bool, str]:
        """Re-queue a failed task for another attempt.

        Only failed tasks can be retried, and only while retries remain
        (max_retries per record). The re-queued record keeps its id and
        error history so the retry is traceable. Returns
        (True, task id) or (False, reason).
        """
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return False, 'Task not found.'
            if record.status != STATUS_FAILED:
                return False, f"Only failed tasks can be retried — this one is {record.status}."
            if record.retries >= record.max_retries:
                return False, (
                    f"Retry limit reached ({record.max_retries} retries) — "
                    'edit the settings and start a fresh run instead.'
                )
            record.retries += 1
            record.status = STATUS_QUEUED
            record.error = ''
            record.progress_done = 0
            record.started_at = None
            record.finished_at = None
            self._order.append(record.id)
            return True, record.id

    # -- progress / live state ------------------------------------------
    def update_progress(self, task_id: str, done: int, total: int = 0,
                        current_browser: str = '', current_target: str = '') -> bool:
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return False
            record.progress_done = max(0, int(done))
            if total:
                record.progress_total = max(0, int(total))
            if current_browser:
                record.current_browser = current_browser
            if current_target:
                record.current_target = current_target
            return True

    def append_log(self, task_id: str, message: str) -> bool:
        """Append one line to a task's own log (bounded, newest kept)."""
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return False
            record.log.append(message)
            return True

    # -- history / counters ---------------------------------------------
    def history(self) -> List[TaskRecord]:
        """Terminal records, most recent first."""
        with self._lock:
            return list(reversed(self._history))

    def all_records(self) -> List[TaskRecord]:
        """Every known record: live tasks first, then history (newest first)."""
        with self._lock:
            live = [self._records[tid] for tid in self._order
                    if tid in self._records
                    and self._records[tid].status in ACTIVE_STATUSES]
            seen = {r.id for r in live}
            done = [r for r in reversed(self._history) if r.id not in seen]
            return live + done

    def counters(self) -> Dict[str, int]:
        """Task counters for the Dashboard (live + history)."""
        with self._lock:
            counts = {
                'total_tasks': len(self._records),
                'queued_tasks': 0,
                'running_tasks': 0,
                'paused_tasks': 0,
                'completed_tasks': 0,
                'failed_tasks': 0,
                'stopped_tasks': 0,
            }
            for record in self._records.values():
                key = f'{record.status}_tasks'
                if key in counts:
                    counts[key] += 1
            return counts

    def dashboard_counters(self, active_browsers: int = 0,
                           configured_browsers: int = 0,
                           total_profiles: int = 0) -> Dict[str, int]:
        """Dashboard counters: task counts plus live browser numbers.

        Browser/profile numbers are supplied by the caller (the GUI
        reads them from the live worker / lifecycle) — this module
        never touches a browser itself.
        """
        counts = self.counters()
        counts.update({
            'active_browsers': max(0, int(active_browsers)),
            'configured_browsers': max(0, int(configured_browsers)),
            'total_profiles': max(0, int(total_profiles)),
        })
        return counts
