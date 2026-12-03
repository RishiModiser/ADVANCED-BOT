"""Mocked functional tests for Orbita W5 task management + GUI wiring.

Workstream W5 (task queue / pause / resume / retry / history /
dashboard counters + the AutomationWorker pause/task hooks and the
slot-pool pause gate). Run with plain Python — no pytest, no Qt, no
Playwright, no network, no browsers:

    python3 tests/test_task_manager.py

from the repository root. Exit 0 = all checks pass.

Method: task_manager.py is stdlib-only so it is imported directly.
The worker methods are extracted from humanexbot_v5.py with ``ast``
(parse-only — the app is never imported) and executed on a fake
worker with a fake log sink. Synthetic data only — no real proxies,
credentials, or browsers.
"""

import ast
import asyncio
import sys
import threading
import time
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from task_manager import (  # noqa: E402
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PAUSED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_STOPPED,
    PauseController,
    TaskQueue,
    TaskRecord,
)

MAIN_SRC = (REPO_ROOT / "humanexbot_v5.py").read_text(encoding="utf-8")

FAILURES = []


def check(name, condition, detail=""):
    """Record one check; print PASS/FAIL immediately."""
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


def extract_methods(source, class_name, method_names):
    """Return {name: source} for methods of one class."""
    tree = ast.parse(source)
    found = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name in method_names:
                        found[item.name] = ast.get_source_segment(source, item)
    missing = set(method_names) - set(found)
    if missing:
        raise AssertionError(f"methods not found in {class_name}: {sorted(missing)}")
    return found


def make_record(website='https://example.com', keywords=(), visit_type='direct', browsers=2):
    return TaskRecord(
        website=website, keywords=tuple(keywords),
        visit_type=visit_type, browser_count=browsers,
    )


# ----------------------------------------------------------------------
# TaskQueue: enqueue / duplicate prevention
# ----------------------------------------------------------------------
def test_enqueue_and_duplicates():
    queue = TaskQueue()
    ok, task_id = queue.enqueue(make_record())
    check("enqueue accepts a fresh task", ok and isinstance(task_id, str))
    check("fresh task is queued", queue.get(task_id).status == STATUS_QUEUED)

    # Exact duplicate while active -> refused.
    ok2, reason = queue.enqueue(make_record())
    check("duplicate task refused while active", not ok2 and 'Duplicate' in reason)

    # Same website, different visit type -> different task, accepted.
    ok3, _ = queue.enqueue(make_record(visit_type='search', keywords=('wordle',)))
    check("same website, different visit type accepted", ok3)

    # Keyword normalisation: case / whitespace must not dodge the guard.
    ok4, _ = queue.enqueue(make_record(visit_type='search', keywords=(' Wordle ',)))
    check("duplicate with differently-cased keyword refused", not ok4)

    # Different keywords -> different task.
    ok5, _ = queue.enqueue(make_record(visit_type='search', keywords=('other',)))
    check("different keywords accepted", ok5)

    # A finished task does not block a fresh run of the same task.
    queue2 = TaskQueue()
    ok, tid = queue2.enqueue(make_record())
    queue2.start_task(tid)
    queue2.mark_completed(tid)
    ok6, _ = queue2.enqueue(make_record())
    check("completed task does not block re-run", ok6)


def test_start_complete_history():
    queue = TaskQueue()
    _ok, tid = queue.enqueue(make_record())
    started = queue.start_task(tid)
    check("start_task marks running", started is not None and started.status == STATUS_RUNNING)
    check("start_task counts an attempt", started.attempts == 1)
    check("start_task on a running task returns None", queue.start_task(tid) is None)
    check("current_task finds the running task",
          queue.current_task() is not None and queue.current_task().id == tid)
    check("mark_completed closes the task", queue.mark_completed(tid))
    check("completed task is terminal",
          queue.get(tid).status == STATUS_COMPLETED and queue.get(tid).finished_at is not None)
    check("history holds the completed task",
          len(queue.history()) == 1 and queue.history()[0].id == tid)
    check("mark_completed twice is refused", not queue.mark_completed(tid))
    check("current_task is None after completion", queue.current_task() is None)


def test_fail_and_stop_record_errors():
    queue = TaskQueue()
    _ok, tid = queue.enqueue(make_record())
    queue.start_task(tid)
    check("mark_failed records the error",
          queue.mark_failed(tid, 'proxy connection failed')
          and queue.get(tid).error == 'proxy connection failed'
          and queue.get(tid).error_history == ['proxy connection failed'])
    check("failed task is in history as failed",
          queue.history()[0].status == STATUS_FAILED)

    _ok, tid2 = queue.enqueue(make_record(website='https://other.example'))
    queue.start_task(tid2)
    check("mark_stopped closes the task", queue.mark_stopped(tid2))
    check("stopped task status", queue.get(tid2).status == STATUS_STOPPED)


def test_pause_resume():
    queue = TaskQueue()
    _ok, tid = queue.enqueue(make_record())
    check("pause of a queued task is refused", not queue.pause_task(tid)[0])
    queue.start_task(tid)
    ok, _ = queue.pause_task(tid)
    check("pause_task pauses a running task",
          ok and queue.get(tid).status == STATUS_PAUSED
          and queue.pause_controller.is_paused)
    check("resume_task resumes a paused task",
          queue.resume_task(tid)[0] and queue.get(tid).status == STATUS_RUNNING
          and not queue.pause_controller.is_paused)
    check("resume of a running task is refused", not queue.resume_task(tid)[0])
    check("pause_all pauses the run", queue.pause_all() == 1
          and queue.get(tid).status == STATUS_PAUSED)
    check("resume_all resumes the run", queue.resume_all() == 1
          and queue.get(tid).status == STATUS_RUNNING)


def test_retry():
    queue = TaskQueue()
    _ok, tid = queue.enqueue(make_record())
    queue.start_task(tid)
    check("retry of a running task is refused", not queue.retry_task(tid)[0])
    queue.mark_failed(tid, 'boom')
    ok, _ = queue.retry_task(tid)
    record = queue.get(tid)
    check("retry re-queues a failed task",
          ok and record.status == STATUS_QUEUED and record.retries == 1)
    check("retry keeps the error history", record.error_history == ['boom'])
    check("retry clears the last error", record.error == '')
    queue.start_task(tid)
    queue.mark_failed(tid, 'boom again')
    queue.retry_task(tid)
    queue.start_task(tid)
    queue.mark_failed(tid, 'boom third')
    queue.retry_task(tid)
    check("retry limit is enforced (3 retries)",
          not queue.retry_task(tid)[0] and queue.get(tid).retries == 3)


def test_counters_and_dashboard():
    queue = TaskQueue()
    _ok, t1 = queue.enqueue(make_record(website='https://a.example'))
    _ok, t2 = queue.enqueue(make_record(website='https://b.example'))
    _ok, t3 = queue.enqueue(make_record(website='https://c.example'))
    queue.start_task(t1)
    queue.mark_completed(t1)
    queue.start_task(t2)
    queue.mark_failed(t2, 'x')
    counts = queue.counters()
    check("counters: 1 queued / 1 completed / 1 failed",
          counts['queued_tasks'] == 1 and counts['completed_tasks'] == 1
          and counts['failed_tasks'] == 1 and counts['total_tasks'] == 3,
          str(counts))
    dash = queue.dashboard_counters(
        active_browsers=2, configured_browsers=3, total_profiles=5)
    check("dashboard counters merge browser/profile numbers",
          dash['active_browsers'] == 2 and dash['configured_browsers'] == 3
          and dash['total_profiles'] == 5 and dash['completed_tasks'] == 1,
          str(dash))
    check("all_records lists live first, then history",
          [r.id for r in queue.all_records()] == [t3, t2, t1])


def test_progress_and_logs_bounded():
    queue = TaskQueue()
    _ok, tid = queue.enqueue(make_record())
    queue.start_task(tid)
    check("update_progress stores done/total",
          queue.update_progress(tid, 3, 10, 'Browser 2', 'https://example.com')
          and queue.get(tid).progress_done == 3
          and queue.get(tid).progress_total == 10
          and queue.get(tid).current_browser == 'Browser 2'
          and queue.get(tid).current_target == 'https://example.com')
    for i in range(250):
        queue.append_log(tid, f'line {i}')
    record = queue.get(tid)
    check("per-task log is bounded to 200 lines", len(record.log) == 200,
          f"len={len(record.log)}")
    check("per-task log keeps the newest lines", record.log[-1] == 'line 249')


def test_thread_safety_no_duplicate_runs():
    queue = TaskQueue()
    results = []

    def _try_enqueue():
        results.append(queue.enqueue(make_record())[0])

    threads = [threading.Thread(target=_try_enqueue) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("concurrent duplicate enqueues: exactly one wins",
          results.count(True) == 1 and queue.counters()['total_tasks'] == 1,
          str(results))


# ----------------------------------------------------------------------
# PauseController: async gate
# ----------------------------------------------------------------------
def test_pause_controller_async():
    controller = PauseController()
    check("controller starts unpaused", not controller.is_paused)
    check("request_pause pauses", controller.request_pause())
    check("second request_pause is a no-op", not controller.request_pause())

    async def _wait_then_resume():
        async def _releaser():
            await asyncio.sleep(0.05)
            controller.request_resume()

        await asyncio.gather(controller.wait_if_paused(), _releaser())

    started = time.monotonic()
    asyncio.run(_wait_then_resume())
    check("wait_if_paused blocks until resume",
          time.monotonic() - started >= 0.05 and not controller.is_paused)

    # Stop wins over pause: the wait must exit even while paused.
    controller.request_pause()

    async def _wait_stopped():
        await controller.wait_if_paused(is_stopped=lambda: True)

    started = time.monotonic()
    asyncio.run(_wait_stopped())
    check("wait_if_paused exits immediately on Stop",
          time.monotonic() - started < 0.5)
    check("pause still set after a Stop-exit (caller clears it)",
          controller.is_paused)
    controller.request_resume()


# ----------------------------------------------------------------------
# AutomationWorker methods, extracted from the real file (parse-only)
# ----------------------------------------------------------------------
def build_fake_worker(config):
    methods = extract_methods(
        MAIN_SRC, 'AutomationWorker',
        ['request_pause', 'request_resume', '_wait_if_paused',
         '_register_run_task', '_finish_run_task', 'is_paused'],
    )
    namespace = {'TaskRecord': TaskRecord, 'Optional': Optional}
    class_src = (
        "class FakeWorker:\n"
        "    def __init__(self, config, task_queue, pause_controller):\n"
        "        self.config = config\n"
        "        self.task_queue = task_queue\n"
        "        self.pause_controller = pause_controller\n"
        "        self.current_task_id = None\n"
        "        self.running = True\n"
        "        self.logs = []\n"
        "    def emit_log(self, message, level='INFO'):\n"
        "        self.logs.append((level, message))\n"
    )
    for name in ['request_pause', 'request_resume', '_wait_if_paused',
                 '_register_run_task', '_finish_run_task', 'is_paused']:
        for line in methods[name].splitlines():
            class_src += f"    {line}\n" if line.strip() else "\n"
    exec(compile(class_src, '<fake-worker>', 'exec'), namespace)
    # ast.get_source_segment starts at the `def` line, so the
    # @property decorator on is_paused is not in the segment — re-apply
    # it here (the real code carries the decorator).
    namespace['FakeWorker'].is_paused = property(namespace['FakeWorker'].is_paused)
    return namespace['FakeWorker'](config, TaskQueue(), PauseController())


def test_worker_pause_resume():
    worker = build_fake_worker({'url_list': ['https://example.com']})
    worker._register_run_task()
    check("worker registers one task for the run",
          worker.current_task_id is not None)
    check("worker pause pauses the task and the gate",
          worker.request_pause() and worker.is_paused
          and worker.task_queue.get(worker.current_task_id).status == STATUS_PAUSED)
    check("worker pause is a no-op while already paused",
          not worker.request_pause())
    check("worker resume resumes the task and the gate",
          worker.request_resume() and not worker.is_paused
          and worker.task_queue.get(worker.current_task_id).status == STATUS_RUNNING)
    check("worker resume is a no-op while not paused",
          not worker.request_resume())


def test_worker_register_dedupes():
    worker = build_fake_worker({'url_list': ['https://example.com'],
                                'visit_type': 'direct'})
    first = worker._register_run_task()
    check("first registration returns a task id", first is not None)
    second = worker._register_run_task()
    check("second registration of the same run is refused (no duplicate)",
          second is None and worker.task_queue.counters()['total_tasks'] == 1)
    worker._finish_run_task('clean')
    check("clean finish completes the task",
          worker.task_queue.get(first).status == STATUS_COMPLETED)

    # A retried (re-queued) task is restarted, not duplicated.
    worker2 = build_fake_worker({'url_list': ['https://retry.example'],
                                 'visit_type': 'search',
                                 'search_keyword': 'wordle'})
    first2 = worker2._register_run_task()
    worker2._finish_run_task('error', 'proxy died')
    ok, _ = worker2.task_queue.retry_task(first2)
    check("failed task can be retried", ok)
    restarted = worker2._register_run_task()
    check("retry restarts the same record (no duplicate)",
          restarted == first2
          and worker2.task_queue.counters()['total_tasks'] == 1
          and worker2.task_queue.get(first2).status == STATUS_RUNNING)
    worker2._finish_run_task('stopped')
    check("stopped finish marks the task stopped",
          worker2.task_queue.get(first2).status == STATUS_STOPPED)


def test_worker_wait_if_paused():
    worker = build_fake_worker({'url_list': ['https://example.com']})
    worker._register_run_task()
    worker.request_pause()

    async def _release():
        await asyncio.sleep(0.05)
        worker.request_resume()

    async def _run():
        await asyncio.gather(worker._wait_if_paused(), _release())

    started = time.monotonic()
    asyncio.run(_run())
    check("worker pause gate blocks until resume", time.monotonic() - started >= 0.05)

    # Stop exits the gate while still paused.
    worker.request_pause()
    worker.running = False
    started = time.monotonic()
    asyncio.run(worker._wait_if_paused())
    check("worker pause gate exits immediately on Stop",
          time.monotonic() - started < 0.5)


def test_pool_hook_present():
    tree = ast.parse(MAIN_SRC)
    pool_src = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == 'AutomationWorker':
            for item in node.body:
                if isinstance(item, ast.AsyncFunctionDef) and item.name == '_run_slot_pool':
                    pool_src = ast.get_source_segment(MAIN_SRC, item)
    check("_run_slot_pool exists", pool_src is not None)
    check("slot pool waits on the pause gate before launching",
          pool_src is not None and '_wait_if_paused' in pool_src)


def test_gui_wiring_present():
    """Static presence checks for the GUI additions (no Qt needed)."""
    tree = ast.parse(MAIN_SRC)
    gui_methods = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == 'AppGUI':
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    gui_methods.add(item.name)
    for name in ['create_dashboard_tab', 'pause_automation',
                 'resume_automation', 'retry_failed_tasks',
                 '_refresh_dashboard', '_refresh_task_table',
                 '_refresh_browser_list', '_close_orphaned_browsers',
                 '_on_task_selected', '_update_task_buttons']:
        check(f"AppGUI has {name}", name in gui_methods)
    check("Dashboard tab is added to the stacked widget",
          "self.stacked_widget.addWidget(self.create_dashboard_tab())" in MAIN_SRC)
    check("Dashboard is a sidebar entry",
          "('📊 Dashboard', 8)" in MAIN_SRC)
    check("worker is handed the shared queue + pause gate",
          "task_queue=self.task_queue" in MAIN_SRC
          and "pause_controller=self.pause_controller" in MAIN_SRC)
    check("Pause/Resume buttons exist in the Control tab",
          "self.pause_btn" in MAIN_SRC and "self.resume_btn" in MAIN_SRC)


def test_rebase_fixes_present():
    """W6 fixes applied by the #192 rebase (fresh PR, base 1e884033).

    Static source checks — the rebase moved Dashboard to sidebar index
    8 (Profiles keeps 7), gated in-slot relaunches on pause (M5),
    cleared slot->profile registrations at Start with runs pool-only
    until a selection UI exists (M6), kept both import blocks (M14),
    and counts ProfileStore records for total profiles (M11).
    """
    tree = ast.parse(MAIN_SRC)
    worker_src = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == 'AutomationWorker':
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    worker_src[item.name] = ast.get_source_segment(MAIN_SRC, item)
    # run_rpa_concurrent is nested inside run_rpa_mode — find it by walk.
    rpa_src = None
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_rpa_concurrent':
            rpa_src = ast.get_source_segment(MAIN_SRC, node)
    gui_src = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == 'AppGUI':
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    gui_src[item.name] = ast.get_source_segment(MAIN_SRC, item)

    # Sidebar (§2a): Profiles keeps 7, Dashboard is 8 and comes after it.
    check("Profiles keeps sidebar index 7",
          "('👤 Browser Profiles', 7)" in MAIN_SRC)
    check("Dashboard is sidebar index 8",
          "('📊 Dashboard', 8)" in MAIN_SRC)
    check("Dashboard nav entry comes after Profiles",
          MAIN_SRC.index("('👤 Browser Profiles', 7)")
          < MAIN_SRC.index("('📊 Dashboard', 8)"))
    check("switch_content refreshes Dashboard at index 8",
          "if index == 8:" in MAIN_SRC)
    check("Profiles widget is stacked before Dashboard",
          MAIN_SRC.index("addWidget(self.create_profiles_tab())")
          < MAIN_SRC.index("addWidget(self.create_dashboard_tab())"))
    # M14: both import blocks kept (W2 first, then W5).
    check("both W2 and W5 import blocks present",
          "from profile_manager import" in MAIN_SRC
          and "from task_manager import" in MAIN_SRC)
    check("profile_manager import comes before task_manager import",
          MAIN_SRC.index("from profile_manager import")
          < MAIN_SRC.index("from task_manager import"))
    # M5: pause gates in-slot relaunches, not just the pool loop.
    check("run_browser_instance waits on the pause gate",
          worker_src.get('run_browser_instance') is not None
          and '_wait_if_paused' in worker_src['run_browser_instance'])
    check("run_rpa_concurrent waits on the pause gate",
          rpa_src is not None and '_wait_if_paused' in rpa_src)
    # M6: fresh run clears slot->profile registrations; runs pool-only.
    check("start_automation clears slot profiles at run start",
          gui_src.get('start_automation') is not None
          and 'clear_slot_profiles()' in gui_src['start_automation'])
    # M11: total profiles counted from ProfileStore records, dir fallback kept.
    dash = gui_src.get('_refresh_dashboard') or ''
    check("_refresh_dashboard counts ProfileStore records",
          'list_profiles()' in dash)
    check("_refresh_dashboard keeps the dir-count fallback",
          "app_data_path('profiles')" in dash)


if __name__ == '__main__':
    test_enqueue_and_duplicates()
    test_start_complete_history()
    test_fail_and_stop_record_errors()
    test_pause_resume()
    test_retry()
    test_counters_and_dashboard()
    test_progress_and_logs_bounded()
    test_thread_safety_no_duplicate_runs()
    test_pause_controller_async()
    test_worker_pause_resume()
    test_worker_register_dedupes()
    test_worker_wait_if_paused()
    test_pool_hook_present()
    test_gui_wiring_present()
    test_rebase_fixes_present()
    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): {FAILURES}")
        sys.exit(1)
    print("All W5 task-manager checks passed.")
