"""Non-blocking system requirement detection and installation helpers."""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import platform
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional

from PySide6.QtCore import QObject, QThread, Signal, Slot
from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QLabel, QPushButton, QProgressBar, QVBoxLayout

from app_runtime import SUPPORTED_BROWSERS, app_data_path, browser_installation_status, install_missing_browsers


REQUIRED_PACKAGES = ("PySide6", "playwright", "python-dateutil", "aiohttp", "cryptography")


def _pinned_requirements() -> Dict[str, str]:
    """Parse requirements.txt into {lowercase name: 'name==version'}.

    Installs must use these pinned specs, never a bare ``pip install
    <package>`` / ``--upgrade`` which pulls the latest release and can
    break the app. Missing or unparsable requirements.txt yields an
    empty map and callers fall back to the bare package name.
    """
    pinned: Dict[str, str] = {}
    requirements_file = Path(__file__).resolve().parent / "requirements.txt"
    try:
        for line in requirements_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "==" in line:
                name, version = line.split("==", 1)
                pinned[name.strip().lower()] = f"{name.strip()}=={version.strip()}"
    except OSError:
        pass
    return pinned


@dataclass(frozen=True)
class RequirementStatus:
    name: str
    status: str
    detail: str = ""


def package_status() -> list[RequirementStatus]:
    result = []
    for requirement in REQUIRED_PACKAGES:
        module_name = {"python-dateutil": "dateutil"}.get(requirement, requirement)
        try:
            version = importlib.metadata.version(requirement)
            importlib.import_module(module_name)
            result.append(RequirementStatus(requirement, "Installed", version))
        except (ImportError, importlib.metadata.PackageNotFoundError):
            result.append(RequirementStatus(requirement, "Missing"))
    return result


def runtime_status() -> RequirementStatus:
    if getattr(sys, "frozen", False):
        return RequirementStatus("Python Runtime", "Bundled", sys.version.split()[0])
    return RequirementStatus("Python Runtime", "Available", sys.version.split()[0])


def vcredist_status() -> RequirementStatus:
    if platform.system() != "Windows":
        return RequirementStatus("Microsoft Visual C++ Runtime", "Not applicable")
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    installed = any((system_root / "System32" / name).exists() for name in ("vcruntime140.dll", "msvcp140.dll"))
    return RequirementStatus("Microsoft Visual C++ Runtime", "Installed" if installed else "Missing")


class _InstallWorker(QObject):
    finished = Signal(bool, str)
    progress = Signal(int)

    def __init__(self, action: Callable[[], tuple[bool, str]]) -> None:
        super().__init__()
        self.action = action

    @Slot()
    def run(self) -> None:
        try:
            self.progress.emit(10)
            success, message = self.action()
            self.progress.emit(100 if success else 0)
            self.finished.emit(success, message)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self.finished.emit(False, str(exc))


class SystemRequirementsPanel(QGroupBox):
    """Compact panel that fits the existing Control page without redesigning it."""

    def __init__(self, parent=None) -> None:
        super().__init__("System Requirements & Downloads", parent)
        self._threads: list[QThread] = []
        self._workers: list[_InstallWorker] = []
        self._rows: dict[str, tuple[QLabel, QPushButton]] = {}
        layout = QVBoxLayout(self)
        self._add_row(layout, "Chromium Browser", self._browser_action("chromium"))
        self._add_row(layout, "Firefox Browser", self._browser_action("firefox"))
        runtime = runtime_status()
        self._add_row(layout, "Python Runtime", None, runtime)
        self._add_row(layout, "Required Libraries", self._install_libraries,
                      self._library_summary())
        for package in package_status():
            self._add_row(
                layout,
                f"Library: {package.name}",
                lambda name=package.name: self._install_package(name),
                package,
            )
        self._add_row(layout, "Microsoft Visual C++ Runtime", self._vc_action(),
                      vcredist_status())
        self.refresh()

    def _add_row(self, layout: QVBoxLayout, name: str, action: Optional[Callable[[], tuple[bool, str]]],
                 status: Optional[RequirementStatus] = None) -> None:
        row = QHBoxLayout()
        label = QLabel(name)
        state = QLabel()
        button = QPushButton("View Details" if action is None else "Install / Repair")
        button.setEnabled(action is not None)
        if action is not None:
            button.clicked.connect(lambda: self._start_action(action, state, button))
        row.addWidget(label)
        row.addStretch()
        row.addWidget(state)
        row.addWidget(button)
        layout.addLayout(row)
        self._rows[name] = (state, button)
        if status:
            state.setText(self._format(status))

    @staticmethod
    def _format(status: RequirementStatus) -> str:
        return f"{status.status}{' (' + status.detail + ')' if status.detail else ''}"

    def _library_summary(self) -> RequirementStatus:
        missing = [item.name for item in package_status() if item.status == "Missing"]
        return RequirementStatus("Required Libraries", f"{len(missing)} Missing" if missing else "Installed")

    def _browser_action(self, browser: str) -> Callable[[], tuple[bool, str]]:
        return lambda: self._install_browser(browser)

    def _install_browser(self, browser: str) -> tuple[bool, str]:
        result = install_missing_browsers((browser,))
        ok = result.returncode == 0 and browser_installation_status().get(browser, False)
        return ok, f"{browser.title()} {'ready' if ok else 'installation failed'}"

    def _install_libraries(self) -> tuple[bool, str]:
        missing = [item.name for item in package_status() if item.status == "Missing"]
        if not missing:
            return True, "All required libraries are installed."
        pinned = _pinned_requirements()
        specs = [pinned.get(name.lower(), name) for name in missing]
        flags = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        result = subprocess.run([sys.executable, "-m", "pip", "install", *specs],
                                capture_output=True, text=True, check=False, **flags)
        return result.returncode == 0, (result.stderr or result.stdout or "Library installation finished.").strip()

    def _install_package(self, package: str) -> tuple[bool, str]:
        # Install the version pinned in requirements.txt, not latest.
        # (No --upgrade: upgrading past the pinned version can break the app.)
        spec = _pinned_requirements().get(package.lower(), package)
        flags = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", spec],
            capture_output=True,
            text=True,
            check=False,
            **flags,
        )
        try:
            version = importlib.metadata.version(package)
            importlib.import_module({"python-dateutil": "dateutil"}.get(package, package))
            return result.returncode == 0, f"{package} {version} is available."
        except (ImportError, importlib.metadata.PackageNotFoundError):
            return False, (result.stderr or f"{package} could not be verified.").strip()

    def _vc_action(self) -> Callable[[], tuple[bool, str]]:
        return self._install_vcredist

    def _install_vcredist(self) -> tuple[bool, str]:
        if platform.system() != "Windows":
            return True, "Not applicable on this operating system."
        if vcredist_status().status == "Installed":
            return True, "Microsoft Visual C++ Runtime is already installed."
        target = app_data_path("downloads") / "vc_redist.x64.exe"
        target.parent.mkdir(parents=True, exist_ok=True)
        # Official Microsoft evergreen link (aka.ms/vs/17/release) — the
        # download URL is the official one. NOTE: no SHA-256 is pinned
        # here because Microsoft does not publish a fixed hash for this
        # evergreen link (the binary is re-issued). The size + MZ checks
        # below are only a sanity check, NOT integrity verification, and
        # the download is rejected (fail closed) if either check fails.
        # A published SHA-256 should be pinned here if Microsoft ever
        # provides one for a fixed redistributable build.
        urllib.request.urlretrieve("https://aka.ms/vs/17/release/vc_redist.x64.exe", target)
        if target.stat().st_size < 1_000_000 or target.read_bytes()[:2] != b"MZ":
            target.unlink(missing_ok=True)
            return False, "Downloaded Visual C++ installer failed verification."
        result = subprocess.run(
            [str(target), "/install", "/quiet", "/norestart"],
            capture_output=True,
            text=True,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return (
            result.returncode in (0, 1638, 3010) and vcredist_status().status == "Installed",
            "Microsoft Visual C++ Runtime installation completed."
            if result.returncode in (0, 1638, 3010)
            else (result.stderr or "Microsoft Visual C++ Runtime installation failed."),
        )

    def _start_action(self, action: Callable[[], tuple[bool, str]], state: QLabel, button: QPushButton) -> None:
        if any(thread.isRunning() for thread in self._threads):
            return
        button.setEnabled(False)
        thread = QThread(self)
        worker = _InstallWorker(action)
        worker.moveToThread(thread)
        worker.progress.connect(lambda value: state.setText(f"Working ({value}%)"))
        worker.finished.connect(lambda ok, message: self._action_finished(ok, message, state, button, thread, worker))
        thread.started.connect(worker.run)
        self._threads.append(thread)
        self._workers.append(worker)
        thread.start()

    def _action_finished(self, ok: bool, message: str, state: QLabel, button: QPushButton,
                         thread: QThread, worker: _InstallWorker) -> None:
        state.setText("Installed" if ok else f"Failed: {message[:80]}")
        button.setEnabled(True)
        thread.quit()
        thread.deleteLater()
        if thread in self._threads:
            self._threads.remove(thread)
        if worker in self._workers:
            self._workers.remove(worker)
        self.refresh()

    def refresh(self) -> None:
        browsers = browser_installation_status()
        for browser in SUPPORTED_BROWSERS:
            state, button = self._rows[browser.title() + " Browser"]
            state.setText("Installed" if browsers.get(browser, False) else "Missing")
            button.setText("Repair" if browsers.get(browser, False) else "Install")
        state, _ = self._rows["Required Libraries"]
        state.setText(self._format(self._library_summary()))


class BrowserComponentsPanel(QGroupBox):
    """Required browser components with a Download button per item.

    Shown on the Website Traffic page (the first page the user sees) so a
    missing browser is visible and downloadable without opening Proxy
    Settings. Every download runs the real Playwright installer through
    ``install_missing_browsers`` and reports its real result — never a
    fake success. Reuses the same worker/thread pattern as
    SystemRequirementsPanel.
    """

    all_installed_changed = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__("Required Components", parent)
        self._threads: list[QThread] = []
        self._workers: list[_InstallWorker] = []
        self._rows: dict[str, tuple[QLabel, QPushButton]] = {}
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        note = QLabel("The bot needs these browsers to run. Download each missing one below.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #6b7280; font-size: 11px;")
        layout.addWidget(note)
        for browser in SUPPORTED_BROWSERS:
            self._add_row(layout, browser)
        self.refresh()

    def _add_row(self, layout: QVBoxLayout, browser: str) -> None:
        row = QHBoxLayout()
        label = QLabel(f"{browser.title()} Browser")
        state = QLabel("Checking…")
        button = QPushButton("Download")
        button.clicked.connect(lambda: self._start_download(browser, state, button))
        row.addWidget(label)
        row.addStretch()
        row.addWidget(state)
        row.addWidget(button)
        layout.addLayout(row)
        self._rows[browser] = (state, button)

    def missing_browsers(self) -> list[str]:
        return [name for name, installed in browser_installation_status().items() if not installed]

    def all_installed(self) -> bool:
        return not self.missing_browsers()

    def refresh(self) -> None:
        browsers = browser_installation_status()
        busy = any(thread.isRunning() for thread in self._threads)
        for browser in SUPPORTED_BROWSERS:
            state, button = self._rows[browser]
            installed = browsers.get(browser, False)
            state.setText("Installed" if installed else "Missing")
            button.setText("Reinstall" if installed else "Download")
            button.setEnabled(not busy)
        self.all_installed_changed.emit(all(browsers.values()))

    def _start_download(self, browser: str, state: QLabel, button: QPushButton) -> None:
        if any(thread.isRunning() for thread in self._threads):
            return
        for _, (_, other_button) in self._rows.items():
            other_button.setEnabled(False)
        button.setEnabled(False)
        thread = QThread(self)
        worker = _InstallWorker(lambda: self._install_browser(browser))
        worker.moveToThread(thread)
        worker.progress.connect(lambda value: state.setText(f"Downloading… ({value}%)"))
        worker.finished.connect(
            lambda ok, message: self._download_finished(ok, message, state, thread, worker)
        )
        thread.started.connect(worker.run)
        self._threads.append(thread)
        self._workers.append(worker)
        thread.start()

    def _install_browser(self, browser: str) -> tuple[bool, str]:
        result = install_missing_browsers((browser,))
        ok = result.returncode == 0 and browser_installation_status().get(browser, False)
        if ok:
            return True, f"{browser.title()} is ready."
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return False, detail[-1][:120] if detail else f"{browser.title()} installation failed."

    def _download_finished(self, ok: bool, message: str, state: QLabel,
                           thread: QThread, worker: _InstallWorker) -> None:
        thread.quit()
        thread.deleteLater()
        if thread in self._threads:
            self._threads.remove(thread)
        if worker in self._workers:
            self._workers.remove(worker)
        self.refresh()
        if not ok:
            state.setText(f"Failed: {message[:80]}")
