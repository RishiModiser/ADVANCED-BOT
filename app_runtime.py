"""Runtime paths and browser provisioning helpers for HumanexBot."""

from __future__ import annotations

import os
import platform
import re
import subprocess
import sys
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
# the version the user is known to run (157, from their About Orbita
# screenshot). The first major that answers HTTP 200 wins.
ORBITA_MAJOR_CANDIDATES = (158, 157)


def _executable_reports_version(exe: Path, timeout: int = 10) -> bool:
    """True when ``exe --version`` runs and prints a version string.

    A browser file that exists but cannot even report its version is
    broken, not installed — this is what separates the Installed /
    Broken / Missing states in the Downloads section.
    """
    try:
        result = subprocess.run(
            [str(exe), "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode == 0 and bool((result.stdout or "").strip())
    except (OSError, subprocess.SubprocessError):
        return False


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
            exe = folder / "chrome.exe"
            if not exe.is_file():
                continue
            suffix = folder.name.rsplit("-", 1)[-1]
            match = re.search(r"(\d+)", suffix)
            major = int(match.group(1)) if match else -1
            if best is None or major > best[0]:
                best = (major, exe)
    except OSError:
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


def browser_health() -> Dict[str, str]:
    """Per-browser health: 'installed' | 'broken' | 'missing'.

    Installed means the executable exists AND reports its version; an
    executable that exists but cannot report its version is broken
    (partial/corrupt install), not installed. Only the Playwright
    browsers are covered — Orbita has its own orbita_installation_status().
    One Playwright session resolves all executable paths, then each is
    probed with ``--version`` (a small local probe, not a launch).
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {name: "missing" for name in SUPPORTED_BROWSERS}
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

        paths = asyncio.run(_exe_paths())
    except Exception:
        return {name: "missing" for name in SUPPORTED_BROWSERS}
    health: Dict[str, str] = {}
    for name, exe in paths.items():
        if not exe or not Path(exe).is_file():
            health[name] = "missing"
        elif _executable_reports_version(Path(exe)):
            health[name] = "installed"
        else:
            health[name] = "broken"
    return health


def resource_path(*parts: str) -> Path:
    """Resolve read-only resources from source or a PyInstaller bundle."""
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return root.joinpath(*parts)


def app_data_path(*parts: str) -> Path:
    """Return a writable per-user application-data path."""
    if platform.system() == "Windows":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif platform.system() == "Darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    root = root / APP_NAME
    root.mkdir(parents=True, exist_ok=True)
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
    root.mkdir(parents=True, exist_ok=True)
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

        return asyncio.run(inspect())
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
    """
    flags = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    proc = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **flags
    )
    chunks: list[str] = []
    buf = ""
    assert proc.stdout is not None
    while True:
        data = proc.stdout.read1(8192)
        if not data:
            break
        text = data.decode("utf-8", errors="replace")
        chunks.append(text)
        buf += text
        parts = re.split(r"[\r\n]", buf)
        buf = parts.pop()
        for part in parts:
            if part.strip():
                on_output(part)
    if buf.strip():
        on_output(buf)
    proc.wait()
    return subprocess.CompletedProcess(command, proc.returncode, "".join(chunks), "")


def install_missing_browsers(
    browsers: Iterable[str] = SUPPORTED_BROWSERS,
) -> subprocess.CompletedProcess[str]:
    """Install missing browsers through the bundled or source Playwright CLI."""
    configure_browser_environment()
    return subprocess.run(
        _browser_install_command(browsers),
        capture_output=True,
        text=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def install_missing_browsers_streaming(
    browsers: Iterable[str], on_output: Callable[[str], None]
) -> subprocess.CompletedProcess[str]:
    """Like install_missing_browsers, but streams installer output.

    ``on_output`` receives each output segment as the Playwright
    installer writes it, so the Downloads section can show the real
    download progress (percent / MB) instead of a fake animation.
    """
    configure_browser_environment()
    return run_command_streaming(_browser_install_command(browsers), on_output)


class SingleInstance:
    """Windows-friendly lock file used to prevent duplicate GUI instances."""

    def __init__(self) -> None:
        self.path = app_data_path("instance.lock")
        self._handle = None
        self._owns_lock = False

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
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
            except FileNotFoundError:
                pass


def _process_is_running(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return pid == os.getpid()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
