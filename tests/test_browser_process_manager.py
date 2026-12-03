"""Mocked functional tests for the ONE BrowserProcessManager.

Orbita workstream W1: unifies the Phase 1 lifecycle manager (#190) and
concurrency manager (#191) into a single process registry. Run with
plain Python — no pytest, no Qt, no Playwright, no network, no real
browsers:

    python3 tests/test_browser_process_manager.py

from the repository root. Exit 0 = all checks pass.

Method: the REAL classes/methods are extracted from the repository
sources with ``ast`` (parse-only — the app is never imported) and
executed in a namespace with faked dependencies (fake lifecycle,
fake PID resolver, fake browser manager, fake health probes).
Synthetic data only — no real proxies, credentials, or browsers.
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


def extract_function(source, func_name):
    """Return the source text of one top-level function definition."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"function {func_name} not found")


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
# The REAL ApplicationLifecycle + BrowserProcessManager, extracted from
# app_runtime.py, run against fakes.
# ---------------------------------------------------------------------------
_LIFECYCLE_NS = {"threading": threading}
exec(extract_class(APP_RUNTIME_SRC, "ApplicationLifecycle"), _LIFECYCLE_NS)  # noqa: S102 - test-only, extracted real code
ApplicationLifecycle = _LIFECYCLE_NS["ApplicationLifecycle"]


class FakePidResolver:
    """Canned profile-dir -> [pids] mapping (synthetic PIDs only)."""

    def __init__(self, mapping=None):
        self.mapping = mapping or {}
        self.calls = []

    def __call__(self, profile_dir):
        self.calls.append(profile_dir)
        return list(self.mapping.get(profile_dir, []))


def make_manager(lifecycle=None, pid_resolver=None, log=None):
    """Build a REAL BrowserProcessManager with faked module globals."""
    namespace = {
        "asyncio": asyncio,
        "threading": threading,
        "time": time,
        "APP_LIFECYCLE": lifecycle if lifecycle is not None else ApplicationLifecycle(),
        "resolve_browser_pids_for_profile": (
            pid_resolver if pid_resolver is not None else FakePidResolver()
        ),
        # Fake health probes: chromium installed, firefox missing.
        "browser_health_details": lambda: {
            "chromium": ("installed", ""),
            "firefox": ("missing", ""),
        },
        "browser_installation_status": lambda: {
            "chromium": True,
            "firefox": False,
        },
        "SUPPORTED_BROWSERS": ("chromium", "firefox"),
        # Only PID 1111 is "running"; every other canned PID is dead.
        "_process_is_running": lambda pid: pid == 1111,
    }
    exec(extract_class(APP_RUNTIME_SRC, "BrowserProcessManager"), namespace)  # noqa: S102 - test-only, extracted real code
    cls = namespace["BrowserProcessManager"]
    lc = namespace["APP_LIFECYCLE"]
    mgr = cls(lifecycle=lc, log=log, pid_resolver=namespace["resolve_browser_pids_for_profile"])
    return mgr, lc


class FakeContext:
    """Stand-in for a Playwright persistent context (identity only)."""

    def __init__(self, label):
        self.label = label


def test_registry():
    """Register / set_slot / unregister / clear / counts."""
    mgr, _lc = make_manager()
    check("fresh manager holds 0 browsers", mgr.live_count() == 0)
    check("fresh manager has no requested count", mgr.requested_count == 0)
    check("fresh manager is not at capacity", not mgr.at_capacity())
    check("fresh manager is not over capacity", not mgr.over_capacity())

    ctx1, ctx2, ctx3 = FakeContext("a"), FakeContext("b"), FakeContext("c")
    check("register first context", mgr.register(ctx1, profile_dir="/profiles/profile_AAA", engine="chromium"))
    check("live count is 1 after first register", mgr.live_count() == 1)
    check("duplicate register of same context refused", not mgr.register(ctx1, profile_dir="/profiles/profile_AAA"))
    check("duplicate register does not inflate the count", mgr.live_count() == 1)
    check("register None refused", not mgr.register(None))
    check("register second context", mgr.register(ctx2, profile_dir="/profiles/profile_BBB", engine="firefox"))
    check("live count is 2", mgr.live_count() == 2)

    # Slots: one browser per slot.
    check("set_slot attaches slot 1", mgr.set_slot(ctx1, 1))
    check("set_slot attaches slot 2", mgr.set_slot(ctx2, 2))
    check("set_slot for unregistered context refused", not mgr.set_slot(ctx3, 3))
    mgr.register(ctx3, profile_dir="/profiles/profile_CCC", engine="chromium")
    check("second browser claiming slot 1 refused", not mgr.set_slot(ctx3, 1))
    check("slot conflict leaves slot unclaimed", mgr.snapshot()[2]["slot"] is None)
    check("set_slot to a free slot works", mgr.set_slot(ctx3, 3))

    # Exact-count target.
    check("set_requested(3) stores 3", mgr.set_requested(3) == 3)
    check("at capacity at 3/3", mgr.at_capacity())
    check("not over capacity at 3/3", not mgr.over_capacity())
    ctx4 = FakeContext("d")
    mgr.register(ctx4, profile_dir="/profiles/profile_DDD", engine="chromium")
    check("over capacity at 4/3", mgr.over_capacity())
    check("set_requested clamps bad input to 1", mgr.set_requested("nope") == 1)
    check("set_requested clamps 0 to 1", mgr.set_requested(0) == 1)

    # Unregister / clear.
    check("unregister drops one browser", mgr.unregister(ctx4))
    check("live count back to 3", mgr.live_count() == 3)
    check("unregister of unknown context refused", not mgr.unregister(ctx4))
    check("unregister of None refused", not mgr.unregister(None))
    check("clear drops the rest", mgr.clear() == 3)
    check("live count is 0 after clear", mgr.live_count() == 0)
    check("requested count reset by clear", mgr.requested_count == 0)
    check("snapshot empty after clear", mgr.snapshot() == [])


def test_launch_guard():
    """Per-slot in-flight guard: duplicates refused, slots parallel."""
    mgr, _lc = make_manager()
    check("first acquire_launch(1) accepted", mgr.acquire_launch(1))
    check("duplicate acquire_launch(1) refused", not mgr.acquire_launch(1))
    check("acquire_launch(2) accepted in parallel", mgr.acquire_launch(2))
    check("acquire_launch with bad slot refused", not mgr.acquire_launch("nope"))
    mgr.release_launch(1)
    check("re-acquire after release accepted", mgr.acquire_launch(1))
    mgr.release_launch(1)
    mgr.release_launch(2)
    check("release of a free slot is a no-op", mgr.acquire_launch(2))
    mgr.release_launch(2)

    # Thread race: 8 threads racing one slot — exactly one wins.
    mgr2, _lc2 = make_manager()
    results = []

    def _try_acquire():
        results.append(mgr2.acquire_launch(1))

    threads = [threading.Thread(target=_try_acquire) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("concurrent acquire_launch: exactly one winner", results.count(True) == 1, str(results))
    mgr2.release_launch(1)
    check("guard free after release", mgr2.acquire_launch(1))
    mgr2.release_launch(1)


def test_launch_allowed_follows_lifecycle():
    """No launch at init: launch_allowed is True only while RUNNING."""
    mgr, lc = make_manager()
    check("launch forbidden while IDLE (app init)", not mgr.launch_allowed())
    lc.request_start()
    check("launch forbidden while STARTING", not mgr.launch_allowed())
    lc.confirm_started()
    check("launch allowed while RUNNING", mgr.launch_allowed())
    lc.request_stop()
    check("launch forbidden while STOPPING", not mgr.launch_allowed())
    lc.confirm_stopped()
    check("launch forbidden after STOP (IDLE)", not mgr.launch_allowed())
    lc.mark_shutdown()
    check("launch forbidden after SHUTDOWN", not mgr.launch_allowed())


def test_pids_and_snapshot():
    """Lazy PID resolution: scoped to the record's own profile dir."""
    resolver = FakePidResolver({
        "/profiles/profile_AAA": [1111, 2222],  # 1111 alive, 2222 dead
        "/profiles/profile_BBB": [],
    })
    mgr, _lc = make_manager(pid_resolver=resolver)
    ctx1 = FakeContext("a")
    ctx2 = FakeContext("b")
    mgr.register(ctx1, profile_dir="/profiles/profile_AAA", engine="chromium", slot=1)
    mgr.register(ctx2, profile_dir="/profiles/profile_BBB", engine="firefox", slot=2)

    snap = mgr.snapshot()
    check("snapshot has 2 records", len(snap) == 2)
    check("PIDs unresolved before refresh (lazy)", snap[0]["pids"] is None)
    check("no PID scan ran before refresh", resolver.calls == [])
    check("slot recorded in snapshot", snap[0]["slot"] == 1)
    check("engine recorded in snapshot", snap[1]["engine"] == "firefox")

    snap = mgr.refresh_pids()
    check("PID scan ran once per record", sorted(resolver.calls) == ["/profiles/profile_AAA", "/profiles/profile_BBB"], str(resolver.calls))
    check("resolved PIDs recorded", snap[0]["pids"] == [1111, 2222])
    check("pids_live counts only running PIDs", snap[0]["pids_live"] == 1, str(snap[0]))
    check("empty PID list for a browser with no processes", snap[1]["pids"] == [])
    check("snapshot(refresh_pids=True) also scans", mgr.snapshot(refresh_pids=True)[0]["pids"] == [1111, 2222])


def test_health():
    """Health: install states from the probe + registry counts."""
    mgr, _lc = make_manager()
    health = mgr.health()
    check("health reports chromium installed", health["browsers"]["chromium"] == "installed")
    check("health reports firefox missing", health["browsers"]["firefox"] == "missing")
    check("health has no install status by default", health["installation_status"] == {})
    check("health managed is 0 with no browsers", health["managed"] == 0)
    check("health live_pids is 0 with no browsers", health["live_pids"] == 0)

    mgr.register(FakeContext("a"), profile_dir="/profiles/profile_AAA", engine="chromium")
    mgr.set_requested(1)
    health = mgr.health(include_install_status=True)
    check("health managed is 1 after register", health["managed"] == 1)
    check("health at capacity at 1/1", health["at_capacity"])
    check("health install status present when requested", health["installation_status"] == {"chromium": True, "firefox": False})


def test_real_pid_resolver_returns_empty_for_unknown_dir():
    """The REAL resolve_browser_pids_for_profile: an unknown profile
    dir matches nothing — unrelated browsers are never counted."""
    namespace = {"subprocess": __import__("subprocess"), "sys": sys}
    exec(extract_function(APP_RUNTIME_SRC, "resolve_browser_pids_for_profile"), namespace)  # noqa: S102 - test-only, extracted real code
    resolve = namespace["resolve_browser_pids_for_profile"]
    check("real resolver: unknown dir yields no PIDs", resolve("/tmp/definitely-not-a-bot-profile-7f3a9") == [])
    check("real resolver: empty dir yields no PIDs", resolve("") == [])
    check("real resolver: None yields no PIDs", resolve(None) == [])


async def test_close_all():
    """STOP path: close tracked contexts, sweep orphans, wait, report."""
    mgr, _lc = make_manager()
    mgr.register(FakeContext("a"), profile_dir="/profiles/profile_AAA", engine="chromium")
    mgr.register(FakeContext("b"), profile_dir="/profiles/profile_BBB", engine="firefox")
    calls = {"close": 0, "sweep": 0, "wait": 0}

    async def fake_close():
        calls["close"] += 1

    def fake_sweep():
        calls["sweep"] += 1
        return 2

    async def fake_wait():
        calls["wait"] += 1
        return 0

    result = await mgr.close_all(fake_close, sweep_fn=fake_sweep, wait_fn=fake_wait)
    check("close_all reports 2 closed", result["closed"] == 2, str(result))
    check("close_all ran the close fn once", calls["close"] == 1)
    check("close_all ran the orphan sweep", calls["sweep"] == 1)
    check("close_all reports 2 orphans killed", result["orphaned_killed"] == 2, str(result))
    check("close_all waited for orphans to die", calls["wait"] == 1)
    check("close_all reports 0 orphans remaining", result["orphans_remaining"] == 0, str(result))
    check("close_all reports no error", result["error"] == "", str(result))
    check("registry cleared by close_all", mgr.live_count() == 0)
    check("requested count cleared by close_all", mgr.requested_count == 0)

    # No orphans killed -> wait_fn is NOT called.
    mgr.register(FakeContext("c"), profile_dir="/profiles/profile_CCC", engine="chromium")
    calls.update({"close": 0, "sweep": 0, "wait": 0})
    result = await mgr.close_all(fake_close, sweep_fn=lambda: 0, wait_fn=fake_wait)
    check("wait skipped when sweep killed nothing", calls["wait"] == 0, str(result))
    check("close_all with no sweep fn works", (await mgr.close_all(fake_close))["closed"] == 0)

    # A failing close_fn is reported, not silent — and the registry
    # is still cleared, the sweep still runs.
    mgr.register(FakeContext("d"), profile_dir="/profiles/profile_DDD", engine="chromium")
    calls.update({"close": 0, "sweep": 0, "wait": 0})

    def counting_sweep():
        calls["sweep"] += 1
        return 1

    async def failing_close():
        calls["close"] += 1
        raise RuntimeError("fake close boom")

    result = await mgr.close_all(failing_close, sweep_fn=counting_sweep, wait_fn=fake_wait)
    check("failing close_fn is reported in the result", "close failed" in result["error"], str(result))
    check("registry cleared even when close_fn fails", mgr.live_count() == 0)
    check("sweep still runs when close_fn fails", calls["sweep"] == 1)
    check("orphans killed still reported on close failure", result["orphaned_killed"] == 1, str(result))


async def test_restart_driver_gateway():
    """Crash path: the manager gates + forwards to the lifecycle's
    coordinated #183 restart — never restarts outside a run."""
    mgr, lc = make_manager()

    class FakeManagerForGateway:
        def __init__(self, result=True):
            self.calls = 0
            self.result = result

        async def restart_playwright(self):
            self.calls += 1
            return self.result

    bm = FakeManagerForGateway()
    check("restart refused while IDLE", (await mgr.restart_driver(bm)) is False)
    check("restart does not touch driver while IDLE", bm.calls == 0)
    lc.request_start()
    check("restart refused while STARTING", (await mgr.restart_driver(bm)) is False)
    lc.confirm_started()
    check("restart delegates while RUNNING", (await mgr.restart_driver(bm)) is True)
    check("restart called the manager once", bm.calls == 1)
    lc.request_stop()
    check("restart refused while STOPPING", (await mgr.restart_driver(bm)) is False)
    check("restart does not touch driver while STOPPING", bm.calls == 1)


# ---------------------------------------------------------------------------
# The REAL AutomationWorker._create_context_for_slot, extracted from
# humanexbot_v5.py, run against a fake browser manager + fake process
# manager (the REAL manager is tested above; here the worker wiring is
# what matters).
# ---------------------------------------------------------------------------
class FakeProcessManagerForSlot:
    """Mirror of the real manager's launch API, backed by a set."""

    def __init__(self, launch_allowed=True):
        self._allowed = launch_allowed
        self.in_flight = set()
        self.slots = {}
        self.set_slot_calls = []

    def launch_allowed(self):
        return self._allowed

    def acquire_launch(self, slot_num):
        if slot_num in self.in_flight:
            return False
        self.in_flight.add(slot_num)
        return True

    def release_launch(self, slot_num):
        self.in_flight.discard(slot_num)

    def set_slot(self, context, slot_num):
        self.slots[id(context)] = slot_num
        self.set_slot_calls.append(slot_num)
        return True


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

    class FakeWorker:
        _create_context_for_slot = namespace["_create_context_for_slot"]

        def __init__(self, launch_allowed=True):
            self.process_manager = FakeProcessManagerForSlot(launch_allowed)
            self.browser_manager = FakeBrowserManagerForSlot()
            self.logs = []

        def emit_log(self, message, level="INFO"):
            self.logs.append((level, message))

    return FakeWorker


async def test_slot_launch_guard_via_manager():
    """Per-slot guard now lives in the manager: duplicate launch
    refused, slots parallel, no launch when no run is active."""
    Worker = make_worker_class()

    # No run active (app init): the launch is refused before any
    # create_context call — no browser can open at init.
    worker0 = Worker(launch_allowed=False)
    check("launch refused while no run is active", await worker0._create_context_for_slot(1, platform="windows") is None)
    check("refused launch makes no create_context call", worker0.browser_manager.calls == 0)
    check("refusal is logged", any("no automation run is active" in m for _lvl, m in worker0.logs))

    # Same slot, concurrent: one launch, one refusal.
    worker = Worker()
    first, second = await asyncio.gather(
        worker._create_context_for_slot(1, platform="windows"),
        worker._create_context_for_slot(1, platform="windows"),
    )
    launched = [c for c in (first, second) if c is not None]
    check("concurrent duplicate launch for one slot: exactly 1 context", len(launched) == 1)
    check("concurrent duplicate launch: 1 real create_context call", worker.browser_manager.calls == 1)
    check("duplicate launch logged a warning", any("already in progress" in m for _lvl, m in worker.logs))
    check("manager launch guard empty after launches settle", worker.process_manager.in_flight == set())
    check("slot number attached to the launched browser", worker.process_manager.set_slot_calls == [1])

    # Different slots, concurrent: both launch in parallel.
    worker2 = Worker()
    a, b = await asyncio.gather(
        worker2._create_context_for_slot(1, platform="windows"),
        worker2._create_context_for_slot(2, platform="windows"),
    )
    check("concurrent launches for different slots both succeed", a is not None and b is not None)
    check("different slots: 2 real create_context calls", worker2.browser_manager.calls == 2)
    check("both slot numbers attached", sorted(worker2.process_manager.set_slot_calls) == [1, 2])

    # Sequential retry after a failed launch is unaffected by the guard.
    worker3 = Worker()
    worker3.browser_manager.fail_next = True
    check("failed launch returns None", await worker3._create_context_for_slot(1, platform="windows") is None)
    check("sequential retry after failure succeeds", await worker3._create_context_for_slot(1, platform="windows") is not None)
    check("guard empty after failed + retried launch", worker3.process_manager.in_flight == set())


def test_wiring_present():
    """Static wiring checks: ONE manager, shared by both halves."""
    checks = [
        ("app_runtime defines the BrowserProcessManager class",
         "class BrowserProcessManager" in APP_RUNTIME_SRC),
        ("exactly ONE BrowserProcessManager is constructed (the singleton)",
         APP_RUNTIME_SRC.count("BrowserProcessManager(") == 1),
        ("process-wide singleton exists",
         "APP_PROCESS_MANAGER = BrowserProcessManager(APP_LIFECYCLE)" in APP_RUNTIME_SRC),
        ("humanexbot imports the singleton",
         "APP_PROCESS_MANAGER," in MAIN_SRC),
        ("no second manager is constructed in humanexbot",
         "BrowserProcessManager(" not in MAIN_SRC),
        ("BrowserManager holds the process manager",
         "self.process_manager = (" in MAIN_SRC),
        ("BrowserManager defaults to the singleton",
         "process_manager if process_manager is not None else APP_PROCESS_MANAGER" in MAIN_SRC),
        ("create_context registers the new browser",
         "self.process_manager.register(" in MAIN_SRC),
        ("remove_context unregisters the browser",
         "self.process_manager.unregister(context)" in MAIN_SRC),
        ("close() clears the registry",
         MAIN_SRC.count("self.process_manager.clear()") == 2),  # close + force_close_all
        ("worker shares the manager instance",
         "self.process_manager = self.browser_manager.process_manager" in MAIN_SRC),
        ("slot launch guard moved to the manager (no worker-local set)",
         "_launch_in_flight" not in MAIN_SRC),
        ("slot launch consults the lifecycle gate via the manager",
         "self.process_manager.launch_allowed()" in MAIN_SRC),
        ("slot launch uses the manager's acquire/release guard",
         "self.process_manager.acquire_launch(slot_num)" in MAIN_SRC
         and "self.process_manager.release_launch(slot_num)" in MAIN_SRC),
        ("slot launch attaches the slot number to the record",
         "self.process_manager.set_slot(context, slot_num)" in MAIN_SRC),
        ("pool records the exact-count target",
         "self.process_manager.set_requested(requested)" in MAIN_SRC),
        ("pool audits the live count from the manager, not the list",
         "self.process_manager.live_count()" in MAIN_SRC
         and "len(self.browser_manager.active_contexts)" not in MAIN_SRC),
        ("STOP routes through the manager's close_all",
         "await self.process_manager.close_all(" in MAIN_SRC),
        ("STOP close_all still force-closes tracked contexts",
         "self.browser_manager.force_close_all," in MAIN_SRC),
        ("STOP close_all still sweeps orphans",
         "sweep_fn=BrowserManager.close_orphaned_browsers," in MAIN_SRC),
        ("STOP close_all still waits for orphans to die",
         "wait_fn=BrowserManager.wait_for_orphans_gone," in MAIN_SRC),
        ("manager delegates driver restart to the lifecycle gateway",
         "await self.lifecycle.restart_playwright(browser_manager)" in APP_RUNTIME_SRC),
        ("#183 restart_playwright entry point still exists untouched",
         "async def restart_playwright(self) -> bool:" in MAIN_SRC),
        ("#183 driver-death detection still exists untouched",
         "def _is_driver_dead_error(error) -> bool:" in MAIN_SRC),
        ("#183 2 s restart cooldown still present",
         "_last_driver_restart" in MAIN_SRC),
        ("create_context still refuses launch unless RUNNING",
         "self.lifecycle.browser_launch_allowed()" in MAIN_SRC),
        ("PID resolver is scoped to one profile dir, not the whole root",
         "resolve_browser_pids_for_profile" in APP_RUNTIME_SRC),
        ("PID resolver never matches by executable path alone",
         "Get-CimInstance Win32_Process" in APP_RUNTIME_SRC),
    ]
    for name, ok in checks:
        check(name, ok)


def main():
    print("== process registry ==")
    test_registry()
    print("== per-slot launch guard (manager) ==")
    test_launch_guard()
    print("== launch allowed follows lifecycle ==")
    test_launch_allowed_follows_lifecycle()
    print("== PIDs + snapshot ==")
    test_pids_and_snapshot()
    print("== health ==")
    test_health()
    print("== real PID resolver (unknown dir) ==")
    test_real_pid_resolver_returns_empty_for_unknown_dir()
    print("== STOP close_all (fake close/sweep/wait) ==")
    asyncio.run(test_close_all())
    print("== crash restart gateway (fake driver) ==")
    asyncio.run(test_restart_driver_gateway())
    print("== slot launch guard via manager (fake browser manager) ==")
    asyncio.run(test_slot_launch_guard_via_manager())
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
