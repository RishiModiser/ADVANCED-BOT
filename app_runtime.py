"""Runtime paths and browser provisioning helpers for HumanexBot."""

from __future__ import annotations

import asyncio
import os
import platform
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable

APP_NAME = "HumanexBot"
SUPPORTED_BROWSERS = ("chromium", "firefox")

# Orbita — GoLogin's Chromium-based browser, downloaded by the bot's own
# Downloads section into the bot's own folder (never a GoLogin folder, no
# GoLogin app needed). Download URL verified from GoLogin's own public
# Python SDK (gologinapp/pygologin, gologin/browserManager/browserManager.py):
#   https://orbita-browser-windows.gologin.com/orbita-browser-latest-{major}.zip
# The ZIP extracts (first subfolder's contents) into orbita-browser-{major}/
# with chrome.exe at its top — the same layout the SDK uses, but rooted in
# the bot's own app-data folder instead of ~/.gologin/browser.
ORBITA_WINDOWS_DOWNLOAD_URL = (
    "https://orbita-browser-windows.gologin.com/orbita-browser-latest-{major}.zip"
)
# Majors to try, in order, when downloading Orbita: the newest first, then
# the version the user is known to run. The first major that answers HTTP
# 200 wins. Verified live 3 Dec 2026: 157 and 156 answer 200, 158 is a 404
# (it used to be listed first) — download_orbita_browser also probes a
# small window around these (see _orbita_majors_to_try in
# dependency_manager.py) so the list going stale cannot break downloads.
ORBITA_MAJOR_CANDIDATES = (157, 156)


def _probe_executable_version(exe: Path, timeout: int = 10) -> tuple[bool, str]:
    """Run ``exe --version`` and report (ok, reason).

    Accepts the version string from stdout OR stderr (some builds
    print to stderr). Retries once with a 30 s timeout — a first-run
    AV/SmartScreen scan routinely exceeds 10 s. ``reason`` is "" when
    ok, else a short human reason ("timed out after 10 s", "exit code
    1", "blocked: ...", "no version output") so the Downloads UI can
    say WHY a browser is Broken instead of only "does not run".
    """
    last_reason = "no version output"
    for attempt_timeout in (timeout, 30):
        try:
            result = subprocess.run(
                [str(exe), "--version"],
                capture_output=True,
                text=True,
                timeout=attempt_timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            last_reason = f"timed out after {attempt_timeout} s"
            continue
        except OSError as exc:
            return False, f"blocked: {exc}"
        except subprocess.SubprocessError as exc:
            return False, f"probe failed: {exc}"
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        if result.returncode == 0 and output:
            return True, ""
        if result.returncode != 0:
            last_reason = f"exit code {result.returncode}"
        else:
            last_reason = "no version output"
    return False, last_reason


def _executable_reports_version(exe: Path, timeout: int = 10) -> bool:
    """True when ``exe --version`` runs and prints a version string.

    A browser file that exists but cannot even report its version is
    broken, not installed — this is what separates the Installed /
    Broken / Missing states in the Downloads section. Accepts stderr
    as well as stdout, and retries once at 30 s (see
    _probe_executable_version).
    """
    ok, _reason = _probe_executable_version(exe, timeout)
    return ok


def orbita_browser_root() -> Path:
    """Return the bot's own Orbita folder (inside the bot's app data)."""
    return app_data_path("orbita-browser")


def orbita_browser_path() -> Path:
    """Return the bot's own Orbita chrome.exe, if one is downloaded.

    Globs ``orbita-browser-*/chrome.exe`` under the bot's Orbita folder
    and returns the highest major version found. When nothing is
    downloaded yet, returns the path where the newest candidate would
    live (it simply does not exist yet) — callers must check ``is_file()``.
    Never looks in any GoLogin folder.
    """
    root = orbita_browser_root()
    best: tuple[int, Path] | None = None
    try:
        for folder in root.glob("orbita-browser-*"):
            # GoLogin restructure: never resolve to a ".old" backup
            # folder left behind by an interrupted swap — it holds a
            # stale chrome.exe that must not count as the install.
            if folder.name.endswith(".old"):
                continue
            exe = folder / "chrome.exe"
            if not exe.is_file():
                continue
            suffix = folder.name.rsplit("-", 1)[-1]
            match = re.search(r"(\d+)", suffix)
            major = int(match.group(1)) if match else -1
            if best is None or major > best[0]:
                best = (major, exe)
    except OSError:
        # Unreadable install dir — no Orbita found here; the caller reports "not installed".
        pass
    if best is not None:
        return best[1]
    return root / f"orbita-browser-{ORBITA_MAJOR_CANDIDATES[0]}" / "chrome.exe"


def orbita_installation_status() -> str:
    """'installed' | 'broken' | 'missing' for the bot's own Orbita copy."""
    exe = orbita_browser_path()
    if not exe.is_file():
        return "missing"
    return "installed" if _executable_reports_version(exe) else "broken"


def _browser_exe_paths() -> Dict[str, str]:
    """Resolve Playwright-managed executable paths ({} when unavailable)."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {}
    try:
        import asyncio

        async def _exe_paths() -> Dict[str, str]:
            instance = await async_playwright().start()
            try:
                return {
                    name: str(getattr(instance, name).executable_path)
                    for name in SUPPORTED_BROWSERS
                }
            finally:
                await instance.stop()

        # Quick fix (b): async_playwright().start() spawns the driver
        # with no timeout — a wedged spawn used to hang the caller
        # forever. A Downloads worker stuck here never emits finished,
        # so its row sat at 100% "Downloading..." with no Retry, and a
        # refresh() stuck here froze the whole GUI. Bound it to 60 s
        # (same as the startup watchdog): on timeout the probe reports
        # "missing" and the row fails honestly instead of wedging.
        return asyncio.run(asyncio.wait_for(_exe_paths(), timeout=60))
    except Exception:
        return {}


# Quick fix (ask 1): refresh() re-probes both browsers on every call
# (driver spawn + two --version probes, up to ~80 s under an AV scan),
# and a burst of finishing downloads used to queue one full refresh
# per row — minutes of frozen GUI with rows stuck at 100%. Cache the
# last probe briefly so back-to-back refreshes share one result. The
# cache is cleared whenever an install runs (see
# install_missing_browsers_streaming), so a verification probe right
# after an install is always fresh.
_BROWSER_HEALTH_CACHE_TTL_SECONDS = 30
_BROWSER_HEALTH_CACHE: dict = {"time": 0.0, "details": None}


def _invalidate_browser_health_cache() -> None:
    _BROWSER_HEALTH_CACHE["time"] = 0.0
    _BROWSER_HEALTH_CACHE["details"] = None


def browser_health_details() -> Dict[str, tuple]:
    """Per-browser (state, reason): 'installed' | 'broken' | 'missing'.

    ``reason`` is "" unless the state is 'broken', in which case it is
    the short probe failure reason from _probe_executable_version, so
    the Downloads UI can say why instead of only "does not run".
    Results are cached briefly (see _BROWSER_HEALTH_CACHE_TTL_SECONDS)
    so a burst of Downloads refreshes shares one probe.
    """
    cached_details = _BROWSER_HEALTH_CACHE["details"]
    if cached_details is not None and (
        time.monotonic() - _BROWSER_HEALTH_CACHE["time"]
        < _BROWSER_HEALTH_CACHE_TTL_SECONDS
    ):
        return cached_details
    paths = _browser_exe_paths()
    if not paths:
        details: Dict[str, tuple] = {
            name: ("missing", "") for name in SUPPORTED_BROWSERS
        }
    else:
        details = {}
        for name, exe in paths.items():
            if not exe or not Path(exe).is_file():
                details[name] = ("missing", "")
                continue
            ok, reason = _probe_executable_version(Path(exe))
            details[name] = ("installed", "") if ok else ("broken", reason)
    _BROWSER_HEALTH_CACHE["time"] = time.monotonic()
    _BROWSER_HEALTH_CACHE["details"] = details
    return details


def browser_health() -> Dict[str, str]:
    """Per-browser health: 'installed' | 'broken' | 'missing'.

    Installed means the executable exists AND reports its version; an
    executable that exists but cannot report its version is broken
    (partial/corrupt install), not installed. Only the Playwright
    browsers are covered — Orbita has its own orbita_installation_status().
    One Playwright session resolves all executable paths, then each is
    probed with ``--version`` (a small local probe, not a launch).
    """
    return {
        name: state
        for name, (state, _reason) in browser_health_details().items()
    }


def resource_path(*parts: str) -> Path:
    """Resolve read-only resources from source or a PyInstaller bundle."""
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return root.joinpath(*parts)


def app_data_path(*parts: str) -> Path:
    """Return a writable per-user application-data path.

    Full sweep B8: if the app-data folder cannot be created (redirected
    folder on a dead network path, permissions, disk full), fall back
    to the local temp dir instead of aborting startup — the app can
    still run without file logging. If even the temp dir cannot be
    created, the path is returned uncreated and individual callers
    fail on their own terms instead of crashing startup here.
    """
    if platform.system() == "Windows":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif platform.system() == "Darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    root = root / APP_NAME
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        import tempfile

        root = Path(tempfile.gettempdir()) / APP_NAME
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Both app-data and the tempdir fallback are unwritable — the path is returned anyway and the caller reports the failure.
            pass
    return root.joinpath(*parts)


def browser_root() -> Path:
    """Return the bundled or user-managed Playwright browser directory."""
    bundled = resource_path("playwright-browsers")
    if bundled.exists():
        return bundled
    return app_data_path("playwright-browsers")


def configure_browser_environment() -> Path:
    """Point Playwright at the application-managed browser directory."""
    root = browser_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        # Full sweep B8: same unwritable-app-data fallback as
        # app_data_path — the env var is still set and the browser
        # check worker reports the failure instead of crashing startup.
        pass
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(root))
    return root


def browser_installation_status() -> Dict[str, bool]:
    """Check executable availability for all supported Playwright browsers."""
    configure_browser_environment()
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {name: False for name in SUPPORTED_BROWSERS}

    playwright = None
    try:
        import asyncio

        async def inspect() -> Dict[str, bool]:
            instance = await async_playwright().start()
            try:
                return {
                    name: bool(Path(getattr(instance, name).executable_path).exists())
                    for name in SUPPORTED_BROWSERS
                }
            finally:
                await instance.stop()

        # Quick fix (b): same 60 s bound as _browser_exe_paths — a
        # wedged driver spawn must not hang the startup check (or
        # start_automation, which calls this on the GUI thread)
        # forever.
        return asyncio.run(asyncio.wait_for(inspect(), timeout=60))
    except Exception:
        return {name: False for name in SUPPORTED_BROWSERS}


def _browser_install_command(browsers: Iterable[str]) -> list[str]:
    """Build the Playwright browser-install command (frozen or source)."""
    requested = [name for name in browsers if name in SUPPORTED_BROWSERS]
    if getattr(sys, "frozen", False):
        from playwright._impl._driver import compute_driver_executable

        return [*compute_driver_executable(), "install", *requested]
    return [sys.executable, "-m", "playwright", "install", *requested]


def run_command_streaming(
    command: list[str], on_output: Callable[[str], None]
) -> subprocess.CompletedProcess[str]:
    """Run a command, streaming its merged output as it arrives.

    ``on_output`` is called for each output segment (split on CR/LF) as
    soon as the child writes it, so callers can report REAL download
    progress parsed from the installer's own output. Returns the
    CompletedProcess with the full merged output in ``stdout``.

    R24 F2: a network stall used to hang the Downloads worker forever —
    the read loop waited for EOF and ``proc.wait()`` had no timeout, so
    the row never errored and Retry never became available. Now, if no
    output arrives for 300 s, the child is killed and a non-zero
    CompletedProcess with the partial output is returned instead.
    """
    flags = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    proc = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **flags
    )
    chunks: list[str] = []
    buf = ""
    assert proc.stdout is not None
    # The blocking read runs in a daemon thread feeding a queue, so the
    # main loop can enforce the inactivity deadline (read1 itself takes
    # no timeout, and select() does not work on Windows pipes).
    out_queue: queue.Queue[bytes | None] = queue.Queue()

    def _reader() -> None:
        try:
            while True:
                data = proc.stdout.read1(8192)
                if not data:
                    break
                out_queue.put(data)
        except Exception:
            # A broken pipe just ends the stream; the exit code still decides the command's outcome.
            pass
        finally:
            out_queue.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    deadline = time.monotonic() + 300
    timed_out = False
    while True:
        try:
            data = out_queue.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            timed_out = True
            break
        if data is None:
            break
        deadline = time.monotonic() + 300  # any output resets the deadline
        text = data.decode("utf-8", errors="replace")
        chunks.append(text)
        buf += text
        parts = re.split(r"[\r\n]", buf)
        buf = parts.pop()
        for part in parts:
            if part.strip():
                on_output(part)
    if timed_out:
        proc.kill()
        if buf.strip():
            on_output(buf)
        proc.wait()
        return subprocess.CompletedProcess(command, 1, "".join(chunks), "")
    if buf.strip():
        on_output(buf)
    proc.wait()
    return subprocess.CompletedProcess(command, proc.returncode, "".join(chunks), "")


def install_missing_browsers_streaming(
    browsers: Iterable[str], on_output: Callable[[str], None]
) -> subprocess.CompletedProcess[str]:
    """Like install_missing_browsers, but streams installer output.

    ``on_output`` receives each output segment as the Playwright
    installer writes it, so the Downloads section can show the real
    download progress (percent / MB) instead of a fake animation.
    """
    configure_browser_environment()
    result = run_command_streaming(_browser_install_command(browsers), on_output)
    # Quick fix (ask 1): a browser install changes what the health
    # probe reports — drop the cached result so the verification probe
    # right after this install (and the next refresh) is fresh instead
    # of a stale pre-install "missing".
    _invalidate_browser_health_cache()
    return result


class SingleInstance:
    """Windows-friendly lock file used to prevent duplicate GUI instances."""

    def __init__(self) -> None:
        self.path = app_data_path("instance.lock")
        self._handle = None
        self._owns_lock = False

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Full sweep B8: cannot create the lock dir at all — treat
            # as "cannot acquire" rather than crashing startup.
            return False
        for _ in range(3):
            try:
                # "x+" creates exclusively (atomic) and allows re-reading
                # the file through the same handle for the ownership check.
                self._handle = self.path.open("x+", encoding="ascii")
                self._handle.write(str(os.getpid()))
                self._handle.flush()
            except FileExistsError:
                if not self._remove_stale_lock():
                    return False
                continue
            # Re-check ownership: another process may have replaced the
            # lock between our stale-removal and creation. Only claim the
            # lock if the file still contains our own pid.
            try:
                self._handle.seek(0)
                owner = self._handle.read().strip()
            except OSError:
                owner = None
            if owner != str(os.getpid()):
                self._handle.close()
                self._handle = None
                return False
            self._owns_lock = True
            return True
        return False

    def _remove_stale_lock(self) -> bool:
        try:
            pid = int(self.path.read_text(encoding="ascii").strip())
        except (FileNotFoundError, OSError, ValueError):
            pid = None
        if pid and _process_is_running(pid):
            return False
        # Re-read immediately before unlinking so we only remove the
        # stale lock we just checked — not a fresh lock another process
        # may have created in the meantime.
        try:
            current = int(self.path.read_text(encoding="ascii").strip())
        except (FileNotFoundError, OSError, ValueError):
            current = None
        if current != pid:
            return False
        try:
            self.path.unlink()
        except FileNotFoundError:
            # Already gone — another launch removed it first.
            pass
        except OSError:
            return False
        return True

    def release(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        if self._owns_lock:
            self._owns_lock = False
            try:
                self.path.unlink()
            except (FileNotFoundError, OSError):
                # Full sweep B8: an undeletable lock file must not
                # crash shutdown; the next launch treats a lock whose
                # owner is gone as stale.
                pass


def _windows_process_is_running(pid: int) -> bool:
    """True when the Windows process ``pid`` exists and has not exited.

    Full sweep B1: ``os.kill(pid, 0)`` is a POSIX existence check — on
    Windows CPython implements any signal other than CTRL_C/BREAK_EVENT
    with ``OpenProcess`` + ``TerminateProcess``, i.e. it KILLS the
    target. A liveness check must never terminate anything, so use
    ``OpenProcess(SYNCHRONIZE)`` + ``GetExitCodeProcess`` and compare
    against STILL_ACTIVE instead (access-denied still counts as
    running, so an elevated live instance is never mistaken for a
    stale lock).
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        # Access denied means the process exists but we may not query
        # it (e.g. an elevated first instance): treat it as running,
        # same as the old PermissionError branch — never mistake a live
        # instance for a stale lock. Any other open failure (bad PID,
        # already gone) means not running.
        return kernel32.GetLastError() == 5  # ERROR_ACCESS_DENIED
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _process_is_running(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return pid == os.getpid()
    if os.name == "nt":
        # Full sweep B1: never os.kill(pid, 0) on Windows — it
        # terminates the process it is meant to check.
        return _windows_process_is_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class ApplicationLifecycle:
    """Centralized application lifecycle manager (stability upgrade §1/§2).

    One object owns the answer to "may the app do X right now?" for the
    whole run: GUI-first startup, a single automation run, a single
    worker pool, and Playwright's one-driver-per-lifecycle rule. Every
    transition is guarded by one lock, so the GUI thread (Start/Stop
    buttons) and the worker thread (run/finish) can never observe a
    half-changed phase.

    Phases::

        IDLE ----request_start()----> STARTING --confirm_started()--> RUNNING
          ^                            |    |                         |
          |                            |    |                         | request_stop()
          +------ confirm_stopped() ---+    +---- confirm_stopped() -+
          |                                                  |
          +------------------ confirm_stopped() <---- STOPPING
          |
          +-- mark_shutdown() --> SHUTDOWN (terminal, app is exiting)

    What each guard is for:

    * ``request_start`` — the authoritative double-START gate. The
      old P3-7 guards in ``start_automation`` check the live worker /
      thread, but ``stop()`` clears ``worker.running`` immediately
      while the old run is still closing browsers, and a finished
      thread reports ``isRunning() == False`` before its
      ``finished`` signal is processed — in both windows a second
      START slipped past and overwrote the live worker/thread. This
      gate stays closed from START until ``automation_finished`` has
      joined the thread and called ``confirm_stopped``.
    * ``browser_launch_allowed`` — True only while RUNNING. It is the
      startup guard: ``BrowserManager.create_context`` (the single
      funnel for every visible browser launch) refuses to open a
      window unless a run is active, so no code path — startup check,
      download worker, half-torn-down run — can open Chrome before
      START. STARTING is deliberately not enough: the worker confirms
      RUNNING only once it has actually begun the run.
    * ``acquire_pool`` / ``release_pool`` — the single-pool guard. The
      worker acquires its pool in ``run()`` and releases it in the
      ``finally``; a second pool can never start while one is held,
      even if a second ``AutomationWorker`` is ever constructed
      outside the GUI start path. Release is owner-checked, so one
      worker can never release another's pool.
    * ``request_stop`` / ``confirm_stopped`` — STOP is single-shot
      (a second Stop while STOPPING is rejected) and a new START is
      impossible until the previous instance has fully shut down.

    Driver-crash hook (PR #183 owns the implementation): when that
    fix decides the Playwright driver is dead (ECONNRESET /
    "Connection closed while reading from the driver"), the restart
    itself is ``BrowserManager.restart_playwright()`` — stop the dead
    driver (3 s cap), close its orphaned windows, fresh driver via
    ``initialize()``, 2 s cooldown against double restarts. This
    class is the coordinated entry point for that restart (see
    ``restart_playwright`` below): it adds the lifecycle's permission
    — a restart is meaningful only while a run is active — and
    delegates the work to #183's method. Driver-death DETECTION
    (``_is_driver_dead_error``) lives in #183's probe/launch code,
    not here: this class never decides the driver is dead, it only
    gates and forwards the restart.
    """

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    SHUTDOWN = "shutdown"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._phase = self.IDLE
        self._generation = 0
        self._pool_holder = None

    @property
    def phase(self) -> str:
        """Current phase (``IDLE`` | ``STARTING`` | ``RUNNING`` | ``STOPPING`` | ``SHUTDOWN``)."""
        with self._lock:
            return self._phase

    @property
    def generation(self) -> int:
        """Run counter — increments on every accepted ``request_start``."""
        with self._lock:
            return self._generation

    @property
    def pool_holder(self):
        """Owner token of the live worker pool, or ``None``."""
        with self._lock:
            return self._pool_holder

    def request_start(self) -> tuple[bool, str]:
        """Claim the single automation slot. IDLE -> STARTING.

        Returns ``(True, "")`` on success, else ``(False, reason)``.
        Callers must NOT proceed on failure, and must call
        ``confirm_stopped`` (via ``automation_finished``) on every path
        that accepted a start but never reached RUNNING, or the slot
        stays claimed.
        """
        with self._lock:
            if self._phase == self.IDLE:
                self._phase = self.STARTING
                self._generation += 1
                return True, ""
            reasons = {
                self.STARTING: "automation is already starting",
                self.RUNNING: "automation is already running",
                self.STOPPING: (
                    "the previous run is still stopping — wait for it "
                    "to finish before starting again"
                ),
                self.SHUTDOWN: "the application is shutting down",
            }
            return False, reasons.get(self._phase, "automation cannot start right now")

    def confirm_started(self) -> bool:
        """STARTING -> RUNNING. Called by the worker once the run begins.

        Returns False (no transition) when called outside STARTING —
        the launch guard then stays closed, so a worker that never
        confirmed can never open a browser.
        """
        with self._lock:
            if self._phase != self.STARTING:
                return False
            self._phase = self.RUNNING
            return True

    def request_stop(self) -> tuple[bool, str]:
        """Begin stopping a run. RUNNING/STARTING -> STOPPING.

        Returns ``(True, "")`` on success, else ``(False, reason)``.
        A second Stop while STOPPING is rejected so the stop watchdog
        is never re-armed. Stop must never be *blocked* by this gate:
        callers that see "no automation running" while a worker
        demonstrably exists should still stop the worker.
        """
        with self._lock:
            if self._phase in (self.RUNNING, self.STARTING):
                self._phase = self.STOPPING
                return True, ""
            reasons = {
                self.IDLE: "no automation running",
                self.STOPPING: "stop is already in progress",
                self.SHUTDOWN: "the application is shutting down",
            }
            return False, reasons.get(self._phase, "automation cannot stop right now")

    def confirm_stopped(self) -> bool:
        """Any live phase -> IDLE. Called once the run is fully over.

        Only ``automation_finished`` calls this, after the worker
        thread has been joined and its browsers closed — that is what
        makes "no replacement while the previous instance is still
        shutting down" true. Accepts RUNNING too (a run that finished
        on its own never went through STOPPING). Returns False when
        already IDLE/SHUTDOWN (idempotent — safe to call twice).
        """
        with self._lock:
            if self._phase in (self.STARTING, self.RUNNING, self.STOPPING):
                self._phase = self.IDLE
                return True
            return False

    def mark_shutdown(self) -> None:
        """Terminal transition: no further start/stop is accepted."""
        with self._lock:
            self._phase = self.SHUTDOWN

    def browser_launch_allowed(self) -> bool:
        """True only while a run is active (RUNNING).

        The startup guard: ``BrowserManager.create_context`` consults
        this before opening any window. STARTING is not enough — the
        worker confirms RUNNING first — so nothing can launch between
        START being accepted and the run actually beginning.
        """
        with self._lock:
            return self._phase == self.RUNNING

    async def restart_playwright(self, browser_manager) -> bool:
        """Coordinated Playwright-driver restart — the restart entry point.

        Delegates the actual restart to
        ``BrowserManager.restart_playwright()`` (PR #183: stop the dead
        driver, close its orphaned windows, start a fresh driver).
        This gateway adds the lifecycle's permission: a restart is
        meaningful only while a run is active (RUNNING). Outside a run
        — IDLE, STARTING, STOPPING, SHUTDOWN — it returns False without
        touching the driver, so a restart can never race run shutdown
        or start a driver no run will use. It never launches a browser:
        contexts are re-created by the normal launch path afterwards.

        Driver-death DETECTION is the caller's job (PR #183's
        ``_is_driver_dead_error`` in the probe/launch code); this
        method never decides the driver is dead, it only gates and
        forwards the restart. Returns the restart's own result.
        """
        with self._lock:
            if self._phase != self.RUNNING:
                return False
        return await browser_manager.restart_playwright()

    def acquire_pool(self, owner) -> bool:
        """Claim the single worker pool for ``owner`` (a worker token).

        Returns False while another pool is live. The pool is held
        from ``AutomationWorker.run()`` until its ``finally`` — it is
        independent of the start gate above, so a pool can never be
        duplicated even by a worker built outside the GUI path.
        """
        with self._lock:
            if self._pool_holder is not None:
                return False
            self._pool_holder = owner
            return True

    def release_pool(self, owner) -> bool:
        """Release the worker pool. Only the holding owner may release.

        Returns False when ``owner`` does not hold the pool (including
        when no pool is held) — a worker can never release another
        worker's pool.
        """
        with self._lock:
            if self._pool_holder is not owner:
                return False
            self._pool_holder = None
            return True


# Process-wide lifecycle instance. main() arms it at startup (the
# launch guard starts closed: no browser before START), AppGUI owns
# the start/stop transitions, and AutomationWorker/BrowserManager
# consult it. Constructed here — not lazily — so an import-time
# failure cannot leave the guard half-built.
APP_LIFECYCLE = ApplicationLifecycle()


def resolve_browser_pids_for_profile(profile_dir) -> list:
    """OS PIDs of the browser processes launched for one profile dir.

    Playwright exposes no process handle for a persistent context, so
    a managed browser's PIDs are found the same way the orphan sweep
    finds bot browsers: by scanning the OS process table for a browser
    whose command line contains the context's own profile dir (passed
    as ``--user-data-dir`` / ``-profile`` at launch). The dir is
    unique per context under the bot's profiles root, so this can
    never match an unrelated browser already running on the computer
    — the user's own Chrome carries a different profile dir, and the
    match is narrowed to this ONE dir, not the whole profiles root.
    Never raises; returns [] when the scan fails or nothing matches
    (e.g. the browser has not finished launching yet, or has already
    exited). Windows uses the same case-insensitive IndexOf match as
    ``BrowserManager._orphan_browser_where_filter``; POSIX uses
    ``pgrep -f``.
    """
    if not profile_dir:
        return []
    target = str(profile_dir)
    if sys.platform.startswith("win"):
        escaped = target.replace("'", "''")
        script = (
            "$procs = Get-CimInstance Win32_Process -Filter "
            "\"Name='chrome.exe' OR Name='firefox.exe'\" | "
            "Where-Object { $_.CommandLine -and "
            "$_.CommandLine.IndexOf('" + escaped + "', "
            "[System.StringComparison]::OrdinalIgnoreCase) -ge 0 }; "
            "@($procs | ForEach-Object { $_.ProcessId }) -join ','"
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if result.returncode != 0:
            return []
        pids = []
        for part in (result.stdout or "").split(","):
            part = part.strip()
            if part.isdigit():
                pids.append(int(part))
        return pids
    try:
        result = subprocess.run(
            ["pgrep", "-f", target],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


class BrowserProcessManager:
    """ONE manager for every browser process the bot owns (Orbita §3/§4).

    Unifies the two Phase 1 halves that used to track browsers
    separately: ApplicationLifecycle (#190 — phases, launch gate,
    single pool) and the AutomationWorker slot pool (#191 — per-slot
    states, replacement cap, shutdown-gated replacement). Neither is
    replaced or re-implemented here: the lifecycle still owns phases,
    the pool still owns slot states — this manager owns the PROCESS
    registry both of them read, so "how many browsers are open" has
    exactly one answer, and STOP has exactly one close path.

    Registry: one record per live Playwright persistent context,
    keyed by ``id(context)`` — context, slot number (attached by the
    worker when a slot's launch returns), profile dir, engine, state,
    OS PIDs, launch time. BrowserManager registers on create_context
    and unregisters on remove_context / close / force_close_all (every
    per-profile cleanup site already calls remove_context, so the
    registry mirrors ``active_contexts`` exactly). PIDs are resolved
    lazily via :func:`resolve_browser_pids_for_profile` — never at
    launch, so a slow OS scan cannot delay a slot — and only ever for
    the record's own profile dir, so unrelated browsers are never
    counted. Health is ``browser_health_details()`` (cached 30 s)
    plus the registry; the driver-crash restart stays #183's
    ``BrowserManager.restart_playwright`` behind
    ``ApplicationLifecycle.restart_playwright`` — this manager only
    gates and forwards it via :meth:`restart_driver`, never deciding
    the driver is dead itself.

    Threading: the registry lock guards dict/set mutation only.
    Registration happens on the worker loop thread, snapshots/health
    may be read from the GUI thread, and the launch guard is a plain
    set add/discard under that lock (no await inside). All public
    methods are best-effort and never raise — a manager failure must
    never take down a run; callers check the returned bool/dict.
    """

    def __init__(self, lifecycle=None, log=None, pid_resolver=None):
        # Defaults to the process-wide singleton; AppGUI / the worker
        # pass their own reference down, exactly like the lifecycle.
        self.lifecycle = lifecycle if lifecycle is not None else APP_LIFECYCLE
        # Optional log callable (message, level) — the process-wide
        # singleton is silent; callers log the returned results.
        self._log = log
        self._pid_resolver = pid_resolver or resolve_browser_pids_for_profile
        self._lock = threading.Lock()
        self._records: dict = {}
        # Slot numbers with a context launch currently in progress
        # (moved here from AutomationWorker._launch_in_flight, #191):
        # a retry racing the original launch for the same slot is
        # refused instead of opening a second window for that slot.
        self._launch_in_flight: set = set()
        # Exact-count target for the live run (0 = no run / unset).
        # Set by the slot pool at start; live_count() is checked
        # against it by at_capacity()/over_capacity().
        self._requested = 0

    def _emit(self, message, level="INFO") -> None:
        if self._log is not None:
            try:
                self._log(message, level)
            except Exception:
                # Logging must never break the process manager that calls it.
                pass

    # -- launch gate (lifecycle #190, surfaced for the pool) --------

    def launch_allowed(self) -> bool:
        """True only while a run is active (RUNNING).

        The startup guard, same rule as
        ``ApplicationLifecycle.browser_launch_allowed``: no browser
        may launch during app init, between START and the run actually
        beginning, or while stopping — ``BrowserManager.create_context``
        re-checks the same gate before opening any window.
        """
        try:
            return bool(self.lifecycle.browser_launch_allowed())
        except Exception:
            return False

    def set_requested(self, count) -> int:
        """Record the run's exact browser-count target (pool start).

        Returns the stored target (at least 1, mirroring the pool's
        ``max(1, int(num_concurrent))``). Launch EXACTLY this many:
        the pool spawns one task per slot and the first-wave audit
        compares live_count() against it.
        """
        try:
            requested = max(1, int(count))
        except (TypeError, ValueError):
            requested = 1
        with self._lock:
            self._requested = requested
        return requested

    @property
    def requested_count(self) -> int:
        """The run's exact browser-count target (0 when no run)."""
        with self._lock:
            return self._requested

    def acquire_launch(self, slot_num) -> bool:
        """Claim the in-flight launch guard for one slot.

        Returns False when that slot already has a launch in flight
        (duplicate launch — the caller returns None, exactly like a
        failed launch). Per-slot, so concurrent slots still launch in
        parallel. Every successful acquire must be paired with
        release_launch, which the pool does in a finally.
        """
        try:
            slot = int(slot_num)
        except (TypeError, ValueError):
            return False
        with self._lock:
            if slot in self._launch_in_flight:
                return False
            self._launch_in_flight.add(slot)
            return True

    def release_launch(self, slot_num) -> None:
        """Release one slot's in-flight launch guard (no-op if free)."""
        try:
            slot = int(slot_num)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._launch_in_flight.discard(slot)

    # -- process registry --------------------------------------------

    def register(self, context, profile_dir=None, engine="chromium", slot=None) -> bool:
        """Register a newly launched browser context. Returns False
        (duplicate — caller must NOT count or track it twice) when
        this context object is already registered. ``slot`` is None
        here: BrowserManager does not know slot numbers — the worker
        attaches them with set_slot() when the launch returns.
        """
        if context is None:
            return False
        with self._lock:
            if id(context) in self._records:
                return False
            self._records[id(context)] = {
                "context": context,
                "slot": slot,
                "profile_dir": str(profile_dir) if profile_dir else None,
                "engine": engine or "chromium",
                "state": "active",
                "pids": None,  # resolved lazily by refresh_pids()
                "launched_at": time.monotonic(),
            }
            return True

    def set_slot(self, context, slot_num) -> bool:
        """Attach a slot number to a registered browser. Returns False
        when the context is not registered, or when another live
        browser already claims that slot (one browser per slot — a
        second registration for the same slot is a duplicate launch).
        """
        if context is None:
            return False
        try:
            slot = int(slot_num)
        except (TypeError, ValueError):
            return False
        with self._lock:
            record = self._records.get(id(context))
            if record is None:
                return False
            for other_id, other in self._records.items():
                if other_id != id(context) and other.get("slot") == slot:
                    return False
            record["slot"] = slot
            return True

    def unregister(self, context) -> bool:
        """Drop one browser from the registry. Returns False when it
        was not registered (already gone — never raises). Called by
        BrowserManager.remove_context, so every per-profile cleanup
        site unregisters through it.
        """
        if context is None:
            return False
        with self._lock:
            return self._records.pop(id(context), None) is not None

    def clear(self) -> int:
        """Drop ALL records (run end: close()/force_close_all() have
        closed every context). Returns how many were dropped. Also
        clears the in-flight launch guard and the requested count, so
        no state leaks into the next run.
        """
        with self._lock:
            dropped = len(self._records)
            self._records.clear()
            self._launch_in_flight.clear()
            self._requested = 0
            return dropped

    def live_count(self) -> int:
        """Number of browsers the bot currently manages (live registry
        records). This is the ONE count the slot pool audits against
        the requested number — it mirrors
        ``BrowserManager.active_contexts`` exactly.
        """
        with self._lock:
            return len(self._records)

    def at_capacity(self) -> bool:
        """True when the live count has reached the requested target."""
        return self._requested > 0 and self.live_count() >= self._requested

    def over_capacity(self) -> bool:
        """True when MORE browsers are live than requested (a duplicate
        launch slipped past the guards — must never happen).
        """
        return self._requested > 0 and self.live_count() > self._requested

    # -- PIDs + health -------------------------------------------------

    def refresh_pids(self) -> list:
        """Resolve OS PIDs for every registered browser (lazy: the
        scan runs here, not at launch) and return the snapshot. A
        record whose profile dir yields no PIDs keeps ``pids=[]``
        (browser still launching, or already exited — never counted
        as a live process). Never raises.
        """
        with self._lock:
            records = list(self._records.values())
        for record in records:
            try:
                record["pids"] = list(self._pid_resolver(record.get("profile_dir")) or [])
            except Exception:
                record["pids"] = []
        return self.snapshot()

    def snapshot(self, refresh_pids=False) -> list:
        """One dict per managed browser: slot, engine, profile_dir,
        state, pids (None until refresh_pids()), pids_live (how many
        of the resolved PIDs are still running), launched_at. Safe to
        call from the GUI thread (W5 reads this for the dashboard).
        With refresh_pids=True the OS scan runs first.
        """
        if refresh_pids:
            return self.refresh_pids()
        with self._lock:
            records = list(self._records.values())
        out = []
        for record in records:
            pids = record.get("pids")
            live = 0
            if pids:
                for pid in pids:
                    try:
                        if _process_is_running(pid):
                            live += 1
                    except Exception:
                        # A pid whose liveness cannot be checked is simply not counted live.
                        pass
            out.append({
                "slot": record.get("slot"),
                "engine": record.get("engine"),
                "profile_dir": record.get("profile_dir"),
                "state": record.get("state"),
                "pids": list(pids) if pids is not None else None,
                "pids_live": live,
                "launched_at": record.get("launched_at"),
            })
        return out

    def health(self, include_install_status=False) -> dict:
        """Browser health for the dashboard / run start.

        ``browsers`` is ``browser_health_details()`` — per-browser
        'installed' | 'broken' | 'missing' (cached 30 s, so a burst
        of calls shares one probe) with the broken reason. ``managed``
        / ``live_pids`` come from the registry snapshot (no PID scan
        unless refresh_pids() ran — health itself never scans).
        ``installation_status`` (``browser_installation_status()``)
        is opt-in: it starts a Playwright driver on every call and
        must only run off the worker loop thread, so it is off by
        default and reported as 'unknown' when it cannot run. Never
        raises; unprobeable browsers report 'unknown'.
        """
        try:
            details = browser_health_details()
        except Exception:
            details = {name: ("unknown", "") for name in SUPPORTED_BROWSERS}
        records = self.snapshot()
        install_status = {}
        if include_install_status:
            try:
                install_status = browser_installation_status()
            except Exception:
                install_status = {name: None for name in SUPPORTED_BROWSERS}
        return {
            "browsers": {
                name: state for name, (state, _reason) in details.items()
            },
            "browser_reasons": {
                name: reason for name, (_state, reason) in details.items()
            },
            "installation_status": install_status,
            "requested": self.requested_count,
            "managed": self.live_count(),
            "live_pids": sum(
                len(record["pids"] or []) for record in records
            ),
            "at_capacity": self.at_capacity(),
            "over_capacity": self.over_capacity(),
            "records": records,
        }

    # -- crash + STOP paths (delegate, never re-implement) -------------

    async def restart_driver(self, browser_manager) -> bool:
        """Crash path: restart the dead Playwright driver.

        Delegates to ``ApplicationLifecycle.restart_playwright`` — the
        coordinated #183 entry point (RUNNING-only gate, then
        ``BrowserManager.restart_playwright``: stop the dead driver,
        close its orphaned windows, fresh driver, 2 s cooldown).
        Detection stays in #183's code; this method never decides the
        driver is dead, it only gates and forwards the restart.
        """
        return await self.lifecycle.restart_playwright(browser_manager)

    async def close_all(self, close_fn, sweep_fn=None, wait_fn=None) -> dict:
        """STOP path: close EVERY browser the bot owns, then sweep orphans.

        ``close_fn`` is the awaitable that closes the tracked contexts
        (``BrowserManager.force_close_all``); ``sweep_fn`` is the sync
        orphan killer (``BrowserManager.close_orphaned_browsers``,
        run in a thread so it cannot block the worker loop) and
        ``wait_fn`` the awaitable that waits until the killed orphans
        are actually gone (``BrowserManager.wait_for_orphans_gone`` —
        only called when the sweep killed something). The registry is
        cleared once the close returns, so no closed browser is ever
        counted again; the sweep catches any bot-profile browser the
        registry no longer tracks (previous run, terminated thread).
        Returns {"closed", "orphaned_killed", "orphans_remaining",
        "error"} — never raises, so a failed Stop step is reported,
        not silent.
        """
        result = {
            "closed": 0,
            "orphaned_killed": 0,
            "orphans_remaining": 0,
            "error": "",
        }
        with self._lock:
            tracked = len(self._records)
            for record in self._records.values():
                record["state"] = "stopping"
        result["closed"] = tracked
        try:
            await close_fn()
        except Exception as exc:
            result["error"] = f"close failed: {exc}"
            self._emit(f"BrowserProcessManager close_all: {result['error']}", "WARNING")
        self.clear()
        if sweep_fn is not None:
            try:
                killed = await asyncio.to_thread(sweep_fn)
                result["orphaned_killed"] = int(killed or 0)
            except Exception as exc:
                result["error"] = (result["error"] + "; " if result["error"] else "") + (
                    f"orphan sweep failed: {exc}"
                )
                self._emit(
                    f"BrowserProcessManager close_all: orphan sweep failed: {exc}",
                    "WARNING",
                )
        if wait_fn is not None and result["orphaned_killed"] > 0:
            try:
                result["orphans_remaining"] = int(await wait_fn() or 0)
            except Exception as exc:
                # W7 (rebase onto #194): a failed orphan wait used to
                # vanish silently — report it; orphans may still be
                # exiting, and the caller cannot tell otherwise.
                self._emit(f"BrowserProcessManager close_all: orphan wait failed: {exc}", "WARNING")
        return result


# Process-wide browser process manager: the ONE registry for the
# browsers this app owns. BrowserManager and AutomationWorker share
# this instance (never a second manager), and W2–W5 read it through
# the same object (snapshot()/health()) instead of building their
# own tracking.
APP_PROCESS_MANAGER = BrowserProcessManager(APP_LIFECYCLE)
