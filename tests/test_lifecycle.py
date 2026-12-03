"""Mocked functional tests for the centralized lifecycle manager.

Stability upgrade workstream A (spec section 1 + lifecycle parts of
section 2). Run with plain Python — no pytest, no Qt, no Playwright,
no network:

    python3 tests/test_lifecycle.py

from the repository root. Exit 0 = all checks pass.

Method: the REAL classes/methods are extracted from the repository
sources with ``ast`` (parse-only — the app is never imported) and
executed in a namespace with faked dependencies (fake Playwright
driver, fake log manager, fake browser manager). Synthetic data only
— no real proxies, credentials, or browsers.
"""

import asyncio
import ast
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_RUNTIME_SRC = (REPO_ROOT / "app_runtime.py").read_text(encoding="utf-8")
MAIN_SRC = (REPO_ROOT / "humanexbot_v5.py").read_text(encoding="utf-8")

FAILURES = []


def check(name, condition, detail=""):
    """Record one check; print PASS/FAIL immediately."""
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


def extract_class(source, class_name):
    """Return the source text of one top-level class definition."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"class {class_name} not found")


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
        raise AssertionError(f"methods {missing} not found in {class_name}")
    return found


# ---------------------------------------------------------------------------
# The REAL ApplicationLifecycle, extracted from app_runtime.py.
# ---------------------------------------------------------------------------
_LIFECYCLE_NS = {"threading": threading}
exec(extract_class(APP_RUNTIME_SRC, "ApplicationLifecycle"), _LIFECYCLE_NS)  # noqa: S102 - test-only, extracted real code
ApplicationLifecycle = _LIFECYCLE_NS["ApplicationLifecycle"]


def test_lifecycle_state_machine():
    """Spec tests 1/2/3/11/12 at the state-machine level."""
    lc = ApplicationLifecycle()
    check("fresh lifecycle is IDLE", lc.phase == "idle", lc.phase)
    check("fresh lifecycle forbids browser launch", not lc.browser_launch_allowed())
    check("fresh lifecycle holds no pool", lc.pool_holder is None)
    check("generation starts at 0", lc.generation == 0)

    # Double-START while STARTING is rejected.
    ok, _reason = lc.request_start()
    check("first request_start accepted", ok)
    check("phase is STARTING after request_start", lc.phase == "starting")
    check("launch still forbidden while STARTING", not lc.browser_launch_allowed())
    ok2, reason2 = lc.request_start()
    check("second request_start while STARTING rejected", not ok2, reason2)
    check("generation is 1 after one accepted start", lc.generation == 1)

    # Worker confirms the run: launch opens.
    check("confirm_started moves STARTING -> RUNNING", lc.confirm_started())
    check("phase is RUNNING", lc.phase == "running")
    check("launch allowed while RUNNING", lc.browser_launch_allowed())
    ok3, reason3 = lc.request_start()
    check("request_start while RUNNING rejected", not ok3, reason3)
    check("confirm_started outside STARTING is a no-op", not lc.confirm_started())

    # Single pool guard.
    check("first acquire_pool accepted", lc.acquire_pool("worker-1"))
    check("second acquire_pool rejected", not lc.acquire_pool("worker-2"))
    check("pool holder is worker-1", lc.pool_holder == "worker-1")
    check("wrong owner cannot release pool", not lc.release_pool("worker-2"))
    check("pool still held after wrong-owner release", lc.pool_holder == "worker-1")

    # STOP: single-shot, no replacement while stopping.
    ok4, _r4 = lc.request_stop()
    check("request_stop accepted while RUNNING", ok4)
    check("phase is STOPPING after request_stop", lc.phase == "stopping")
    check("launch forbidden while STOPPING", not lc.browser_launch_allowed())
    ok5, reason5 = lc.request_stop()
    check("second request_stop while STOPPING rejected", not ok5, reason5)
    ok6, reason6 = lc.request_start()
    check("request_start while STOPPING rejected (no replacement during shutdown)", not ok6, reason6)

    # Full stop: pool released, slot released, re-START works.
    check("owner releases pool", lc.release_pool("worker-1"))
    check("pool free after release", lc.pool_holder is None)
    check("confirm_stopped moves STOPPING -> IDLE", lc.confirm_stopped())
    check("phase is IDLE after confirm_stopped", lc.phase == "idle")
    check("launch forbidden while IDLE", not lc.browser_launch_allowed())
    check("confirm_stopped in IDLE is a no-op", not lc.confirm_stopped())
    ok7, _r7 = lc.request_stop()
    check("request_stop in IDLE rejected", not ok7)
    ok8, _r8 = lc.request_start()
    check("re-START after STOP accepted", ok8)
    check("generation is 2 after second accepted start", lc.generation == 2)

    # Natural finish (no Stop pressed): RUNNING -> IDLE directly.
    lc.confirm_started()
    check("confirm_stopped accepts RUNNING (clean finish)", lc.confirm_stopped())
    check("phase IDLE after clean finish", lc.phase == "idle")

    # Aborted start (validation failed after request_start): STARTING -> IDLE.
    lc.request_start()
    check("confirm_stopped accepts STARTING (aborted start)", lc.confirm_stopped())

    # Shutdown is terminal.
    lc.mark_shutdown()
    check("phase is SHUTDOWN", lc.phase == "shutdown")
    ok9, _r9 = lc.request_start()
    check("request_start after shutdown rejected", not ok9)
    ok10, _r10 = lc.request_stop()
    check("request_stop after shutdown rejected", not ok10)
    check("confirm_stopped after shutdown is a no-op", not lc.confirm_stopped())


def test_lifecycle_thread_race():
    """Two threads racing request_start: exactly one wins."""
    lc = ApplicationLifecycle()
    results = []

    def _try_start():
        results.append(lc.request_start()[0])

    threads = [threading.Thread(target=_try_start) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("concurrent request_start: exactly one winner", results.count(True) == 1, str(results))
    check("concurrent request_start: generation is 1", lc.generation == 1)


# ---------------------------------------------------------------------------
# The REAL BrowserManager.initialize / restart_playwright, extracted from
# humanexbot_v5.py, run against a fake Playwright driver.
# ---------------------------------------------------------------------------
class FakeLog:
    def __init__(self):
        self.messages = []

    def log(self, message, level="INFO"):
        self.messages.append((level, message))


class FakePath:
    """Stand-in for pathlib.Path in the extracted initialize()."""

    def __init__(self, value):
        self.value = value

    def exists(self):
        return True


class FakePlaywrightHandle:
    """One fake driver instance; each browser name has an exe path."""

    def __init__(self):
        self.chromium = type("B", (), {"executable_path": "C:/fake/chromium.exe"})()
        self.firefox = type("B", (), {"executable_path": "C:/fake/firefox.exe"})()
        self.stopped = False

    async def stop(self):
        self.stopped = True


class FakeAsyncPlaywright:
    """Counts driver starts; start() sleeps so races actually overlap."""

    def __init__(self):
        self.starts = 0
        self.fail_next = False

    def __call__(self):
        return self

    async def start(self):
        await asyncio.sleep(0.05)
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("fake driver spawn failed")
        self.starts += 1
        return FakePlaywrightHandle()


def make_browser_manager_class():
    """Build a fake BrowserManager carrying the REAL extracted methods."""
    methods = extract_methods(
        MAIN_SRC, "BrowserManager",
        ["initialize", "_initialize_locked", "restart_playwright"],
    )
    fake_pw = FakeAsyncPlaywright()
    orphan_closes = {"calls": 0, "return": 0}

    class _OrphanCloser:
        """Stand-in for BrowserManager.close_orphaned_browsers (static)."""

        @staticmethod
        def close_orphaned_browsers():
            orphan_closes["calls"] += 1
            return orphan_closes["return"]

    namespace = {
        "asyncio": asyncio,
        "time": time,
        "Path": FakePath,
        "SUPPORTED_BROWSERS": ("chromium", "firefox"),
        "configure_browser_environment": lambda: "C:/fake/browser-root",
        "async_playwright": fake_pw,
        "BrowserManager": _OrphanCloser,
    }
    for name, src in methods.items():
        exec(src, namespace)  # noqa: S102 - test-only, extracted real code

    class FakeBrowserManager:
        # REAL extracted methods:
        initialize = namespace["initialize"]
        _initialize_locked = namespace["_initialize_locked"]
        restart_playwright = namespace["restart_playwright"]

        def __init__(self):
            self.log_manager = FakeLog()
            self.playwright = None
            self.browser = None
            self.context = None
            self.active_contexts = []
            self._playwright_init_lock = asyncio.Lock()
            self._playwright_started = False
            # PR #183 cooldown state.
            self._last_driver_restart = 0.0

    return FakeBrowserManager, fake_pw, orphan_closes


async def test_playwright_init_once():
    """Init-once: concurrent first-wave starts share one driver."""
    Manager, fake_pw, _orphan_closes = make_browser_manager_class()
    mgr = Manager()

    results = await asyncio.gather(*[mgr.initialize() for _ in range(5)])
    check("5 concurrent initialize() calls all succeed", all(results), str(results))
    check("5 concurrent initialize() calls start exactly 1 driver", fake_pw.starts == 1, f"starts={fake_pw.starts}")
    check("driver handle recorded", mgr.playwright is not None)
    check("started flag set", mgr._playwright_started is True)

    # Repeat call is a no-op.
    check("repeat initialize() succeeds", await mgr.initialize())
    check("repeat initialize() starts no new driver", fake_pw.starts == 1)

    # After a close-reset (what the REAL close() does), a fresh driver starts.
    mgr.playwright = None
    mgr._playwright_started = False
    check("initialize() after close-reset succeeds", await mgr.initialize())
    check("initialize() after close-reset starts a fresh driver", fake_pw.starts == 2)

    # A failed start leaves no stale reference; the next attempt retries.
    mgr.playwright = None
    mgr._playwright_started = False
    fake_pw.fail_next = True
    check("initialize() with failing driver returns False", not await mgr.initialize())
    check("failed initialize() leaves playwright None", mgr.playwright is None)
    check("failed initialize() clears started flag", mgr._playwright_started is False)
    check("initialize() after failure succeeds", await mgr.initialize())
    check("driver count is 3 after failure + retry", fake_pw.starts == 3)


async def test_playwright_restart_hook():
    """restart_playwright(): PR #183's entry point, REAL extracted method.

    Stop dead driver (3 s cap), close its orphaned windows, fresh
    driver via initialize(), 2 s cooldown against double restarts.
    The lifecycle gateway (ApplicationLifecycle.restart_playwright)
    is what coordinates calls to this; tested separately below.
    """
    Manager, fake_pw, orphan_closes = make_browser_manager_class()
    mgr = Manager()
    await mgr.initialize()
    old_driver = mgr.playwright
    check("driver running before restart", fake_pw.starts == 1)

    orphan_closes["return"] = 2
    check("restart_playwright() succeeds", await mgr.restart_playwright())
    check("restart closes the dead driver's orphaned windows", orphan_closes["calls"] == 1)
    check("restart starts a fresh driver", fake_pw.starts == 2, f"starts={fake_pw.starts}")
    check("restart replaces the driver handle", mgr.playwright is not old_driver)
    check("restart stops the dead driver", old_driver.stopped)
    check("restart leaves started flag set", mgr._playwright_started is True)

    # 2 s cooldown: an immediate second restart reuses the fresh
    # driver instead of restarting again.
    check("immediate second restart returns True (cooldown)", await mgr.restart_playwright())
    check("cooldown restart starts no new driver", fake_pw.starts == 2)

    # Cooldown expired: a restart proceeds and starts a fresh driver.
    mgr._last_driver_restart = time.monotonic() - 5
    check("restart after cooldown succeeds", await mgr.restart_playwright())
    check("restart after cooldown starts a fresh driver", fake_pw.starts == 3)

    # Restart when the driver reference is already gone (dead driver
    # already dropped): the cooldown cannot apply (playwright is
    # None), so it proceeds to a fresh driver.
    mgr.playwright = None
    mgr._last_driver_restart = time.monotonic()
    check("restart with no driver reference succeeds", await mgr.restart_playwright())
    check("restart with no driver reference starts a fresh driver", fake_pw.starts == 4)

    # A failed fresh start returns False — and is NOT masked by the
    # cooldown on retry (playwright is None, so the cooldown check
    # cannot trigger): the retry attempts a real start again.
    mgr.playwright = None
    mgr._playwright_started = False
    fake_pw.fail_next = True
    check("restart with failing driver returns False", not await mgr.restart_playwright())
    check("failed restart leaves playwright None", mgr.playwright is None)
    check("retry after failed restart succeeds", await mgr.restart_playwright())
    check("driver count is 5 after failure + retry", fake_pw.starts == 5)


class FakeManagerForGateway:
    """Minimal browser-manager stand-in for the lifecycle gateway test."""

    def __init__(self, result=True):
        self.calls = 0
        self.result = result

    async def restart_playwright(self):
        self.calls += 1
        return self.result


async def test_lifecycle_restart_gateway():
    """ApplicationLifecycle.restart_playwright: gates, then delegates.

    The gateway is the coordinated restart entry point: it permits a
    restart only while a run is active (RUNNING) and otherwise returns
    False without touching the driver — so a restart can never race
    run shutdown or start a driver no run will use.
    """
    lc = ApplicationLifecycle()
    mgr = FakeManagerForGateway()
    check("gateway refuses restart while IDLE", (await lc.restart_playwright(mgr)) is False)
    check("gateway does not touch driver while IDLE", mgr.calls == 0)

    lc.request_start()
    check("gateway refuses restart while STARTING", (await lc.restart_playwright(mgr)) is False)
    check("gateway does not touch driver while STARTING", mgr.calls == 0)

    lc.confirm_started()
    check("gateway delegates while RUNNING", (await lc.restart_playwright(mgr)) is True)
    check("gateway called the manager once", mgr.calls == 1)

    failing = FakeManagerForGateway(result=False)
    check("gateway returns the manager's failure", (await lc.restart_playwright(failing)) is False)
    check("gateway called the failing manager once", failing.calls == 1)

    lc.request_stop()
    check("gateway refuses restart while STOPPING", (await lc.restart_playwright(mgr)) is False)
    check("gateway does not touch driver while STOPPING", mgr.calls == 1)


# ---------------------------------------------------------------------------
# The REAL AutomationWorker._create_context_for_slot, extracted from
# humanexbot_v5.py, run against a fake browser manager.
# ---------------------------------------------------------------------------
def make_worker_class():
    methods = extract_methods(
        MAIN_SRC, "AutomationWorker", ["_create_context_for_slot"]
    )
    namespace = {}
    exec(methods["_create_context_for_slot"], namespace)  # noqa: S102 - test-only, extracted real code

    class FakeBrowserManagerForSlot:
        def __init__(self):
            self.calls = 0
            self.fail_next = False

        async def create_context(self, **kwargs):
            await asyncio.sleep(0.05)  # in-flight window for the race
            self.calls += 1
            if self.fail_next:
                self.fail_next = False
                return None
            return object()  # sentinel context

    class FakeProcessManagerForSlot:
        """Mirror of the real BrowserProcessManager's launch API."""

        def __init__(self):
            self.in_flight = set()
            self.slots = {}

        def launch_allowed(self):
            return True

        def acquire_launch(self, slot_num):
            if slot_num in self.in_flight:
                return False
            self.in_flight.add(slot_num)
            return True

        def release_launch(self, slot_num):
            self.in_flight.discard(slot_num)

        def set_slot(self, context, slot_num):
            self.slots[id(context)] = slot_num
            return True

    class FakeWorker:
        _create_context_for_slot = namespace["_create_context_for_slot"]

        def __init__(self):
            # Orbita W1: the per-slot launch guard lives in the ONE
            # BrowserProcessManager; the worker only holds the
            # reference (see FakeProcessManagerForSlot above).
            self.process_manager = FakeProcessManagerForSlot()
            self.browser_manager = FakeBrowserManagerForSlot()
            self.logs = []

        def emit_log(self, message, level="INFO"):
            self.logs.append((level, message))

    return FakeWorker


async def test_slot_launch_guard():
    """Per-slot in-flight guard: duplicate launch refused, slots parallel."""
    Worker = make_worker_class()
    worker = Worker()

    # Same slot, concurrent: one launch, one refusal.
    first, second = await asyncio.gather(
        worker._create_context_for_slot(1, platform="windows"),
        worker._create_context_for_slot(1, platform="windows"),
    )
    launched = [c for c in (first, second) if c is not None]
    check("concurrent duplicate launch for one slot: exactly 1 context", len(launched) == 1)
    check("concurrent duplicate launch: 1 real create_context call", worker.browser_manager.calls == 1)
    check("duplicate launch logged a warning", any("already in progress" in m for _lvl, m in worker.logs))
    check("launch guard empty after launches settle", worker.process_manager.in_flight == set())

    # Different slots, concurrent: both launch in parallel.
    worker2 = Worker()
    a, b = await asyncio.gather(
        worker2._create_context_for_slot(1, platform="windows"),
        worker2._create_context_for_slot(2, platform="windows"),
    )
    check("concurrent launches for different slots both succeed", a is not None and b is not None)
    check("different slots: 2 real create_context calls", worker2.browser_manager.calls == 2)

    # Sequential retry after a failed launch is unaffected by the guard.
    worker3 = Worker()
    worker3.browser_manager.fail_next = True
    check("failed launch returns None", await worker3._create_context_for_slot(1, platform="windows") is None)
    check("sequential retry after failure succeeds", await worker3._create_context_for_slot(1, platform="windows") is not None)
    check("guard empty after failed + retried launch", worker3.process_manager.in_flight == set())


async def test_create_context_for_slot_call_shape():
    """P3 regression (master-repair PR-1): every _create_context_for_slot
    call site must pass the slot number as the ONLY positional argument.

    The definition is ``(self, slot_num, **kwargs)`` — a second positional
    (``platform``) raises ``TypeError: ... takes 2 positional arguments
    but 3 were given`` on every non-RPA launch. The old wiring check only
    counted call sites (== 3), so the regression passed the suite.
    AST-parsed from the real source; run against fakes, never app code.
    """
    tree = ast.parse(MAIN_SRC)

    definition = None
    create_context_params = None
    call_sites = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "_create_context_for_slot" and definition is None:
                definition = node
            if node.name == "create_context" and create_context_params is None:
                create_context_params = {
                    a.arg for a in node.args.posonlyargs + node.args.args
                } - {"self"}
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "_create_context_for_slot":
                call_sites.append(node)

    check("definition of _create_context_for_slot exists", definition is not None)
    if definition is not None:
        positional = [a.arg for a in definition.args.posonlyargs + definition.args.args]
        check(
            "definition takes exactly (self, slot_num) positionally",
            positional == ["self", "slot_num"],
            str(positional),
        )
        check(
            "definition accepts the rest only as **kwargs",
            definition.args.vararg is None and definition.args.kwarg is not None,
        )
    check("exactly 3 _create_context_for_slot call sites", len(call_sites) == 3, str(len(call_sites)))
    for i, call in enumerate(call_sites, start=1):
        check(
            f"call site {i} (line {call.lineno}): slot number is the only positional",
            len(call.args) == 1,
            f"{len(call.args)} positional arg(s)",
        )
        if create_context_params is not None:
            unknown = sorted(
                kw.arg for kw in call.keywords if kw.arg is not None and kw.arg not in create_context_params
            )
            check(
                f"call site {i} (line {call.lineno}): keywords match create_context signature",
                not unknown,
                f"unknown keyword(s): {unknown}",
            )

    # Functional proof on the REAL extracted method (fake browser manager):
    # the keyword shape used at the fixed sites launches; the old
    # two-positional shape raises the exact TypeError the bug produced.
    Worker = make_worker_class()
    worker = Worker()
    launched = await worker._create_context_for_slot(
        1,
        platform="windows",
        proxy_override=None,
        engine="Chromium",
        window_bounds={"x": 0, "y": 0, "width": 800, "height": 600},
        profile_fingerprint=None,
    )
    check("keyword call shape launches (real method, fake manager)", launched is not None)
    try:
        await worker._create_context_for_slot(1, "windows")
        check("old two-positional call shape raises TypeError", False, "no error raised")
    except TypeError as exc:
        check(
            "old two-positional call shape raises TypeError",
            "takes 2 positional arguments but 3 were given" in str(exc),
            str(exc),
        )


def test_wiring_present():
    """Static wiring checks: the GUI/worker actually consult the lifecycle."""
    checks = [
        ("app_runtime defines APP_LIFECYCLE singleton",
         "APP_LIFECYCLE = ApplicationLifecycle()" in APP_RUNTIME_SRC),
        ("humanexbot imports APP_LIFECYCLE",
         "APP_LIFECYCLE," in MAIN_SRC),
        ("AppGUI holds the lifecycle",
         "self.lifecycle = APP_LIFECYCLE" in MAIN_SRC),
        ("start_automation claims the slot",
         "self.lifecycle.request_start()" in MAIN_SRC),
        ("start_automation passes lifecycle to the worker",
         "AutomationWorker( config, self.log_manager, self.lifecycle,"
         in " ".join(MAIN_SRC.split())),
        ("start_automation shares the task queue + pause gate (W5)",
         "task_queue=self.task_queue" in MAIN_SRC
         and "pause_controller=self.pause_controller" in MAIN_SRC),
        ("worker confirms the run before launching",
         "self.lifecycle.confirm_started()" in MAIN_SRC),
        ("stop_automation moves to STOPPING",
         "self.lifecycle.request_stop()" in MAIN_SRC),
        ("automation_finished releases the slot",
         "self.lifecycle.confirm_stopped()" in MAIN_SRC),
        ("worker acquires the single pool",
         "self.lifecycle.acquire_pool(self)" in MAIN_SRC),
        ("worker releases the pool on shutdown",
         "self.lifecycle.release_pool(self)" in MAIN_SRC),
        ("create_context consults the launch guard",
         "self.lifecycle.browser_launch_allowed()" in MAIN_SRC),
        ("all launch sites use the per-slot guard",
         MAIN_SRC.count("self._create_context_for_slot(") == 3),  # 3 call sites
        ("no direct create_context call remains in the worker",
         MAIN_SRC.count("self.browser_manager.create_context(") == 1),  # only inside the guard
        ("restart_playwright hook exists for the driver-crash fix",
         "async def restart_playwright(self)" in MAIN_SRC),
        ("restart_playwright has PR #183's 2 s cooldown",
         "_last_driver_restart" in MAIN_SRC),
        ("restart_playwright closes the dead driver's orphaned windows",
         "close_orphaned_browsers" in MAIN_SRC),
        ("lifecycle exposes the coordinated restart entry point",
         "async def restart_playwright(self, browser_manager)" in APP_RUNTIME_SRC),
        ("startup logs the armed lifecycle guard",
         'startup_lifecycle_guard=armed' in MAIN_SRC),
    ]
    for name, ok in checks:
        check(name, ok)


def main():
    print("== ApplicationLifecycle state machine ==")
    test_lifecycle_state_machine()
    print("== request_start thread race ==")
    test_lifecycle_thread_race()
    print("== BrowserManager.initialize init-once (fake driver) ==")
    asyncio.run(test_playwright_init_once())
    print("== BrowserManager.restart_playwright hook (fake driver) ==")
    asyncio.run(test_playwright_restart_hook())
    print("== ApplicationLifecycle.restart_playwright gateway ==")
    asyncio.run(test_lifecycle_restart_gateway())
    print("== per-slot launch guard (fake browser manager) ==")
    asyncio.run(test_slot_launch_guard())
    print("== _create_context_for_slot call shape (P3 regression) ==")
    asyncio.run(test_create_context_for_slot_call_shape())
    print("== static wiring checks ==")
    test_wiring_present()
    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
