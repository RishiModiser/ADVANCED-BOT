"""Non-blocking system requirement detection and installation helpers."""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import platform
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional

from PySide6.QtCore import QObject, QThread, Signal, Slot
from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QLabel, QPushButton, QProgressBar, QVBoxLayout, QWidget

from app_runtime import (
    SUPPORTED_BROWSERS,
    app_data_path,
    browser_installation_status,
    install_missing_browsers_streaming,
    run_command_streaming,
)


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


def _parse_download_progress(text: str) -> Optional[tuple[int, str]]:
    """Extract real download progress from one installer output segment.

    Understands pip / Playwright-style output: ``12.3/45.6 MB``
    (downloaded of total), a bare ``45%``, or a bare ``12.3 MB``
    (amount only, no total -> percent unknown, reported as -1).
    Returns None when the segment carries no measurable progress — the
    caller must not invent a percentage for it.
    """
    match = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*MB", text)
    if match:
        done, total = float(match.group(1)), float(match.group(2))
        percent = int(done * 100 / total) if total > 0 else -1
        return max(0, min(100, percent)), f"{done:g} MB of {total:g} MB"
    match = re.search(r"(\d{1,3})\s*%", text)
    if match:
        return max(0, min(100, int(match.group(1)))), f"{match.group(1)}%"
    match = re.search(r"(\d+(?:\.\d+)?)\s*MB", text)
    if match:
        return -1, f"Downloaded {match.group(1)} MB"
    return None


_INSTALLED_LIKE = ("Installed", "Available", "Bundled")


class _DownloadRow(QWidget):
    """One downloadable item: name, status, action button, progress bar below.

    The bar stays hidden until a download starts; while downloading it
    shows the REAL amount reported by the installer (percent and/or MB
    downloaded of total) — never a fake or fixed animation. On success
    the status shows a green tick + "Installed".
    """

    def __init__(self, name: str, action, parent=None) -> None:
        super().__init__(parent)
        self._action = action
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)
        row = QHBoxLayout()
        self._label = QLabel(name)
        self._state = QLabel()
        self._button = QPushButton("Download")
        self._button.setEnabled(action is not None)
        row.addWidget(self._label)
        row.addStretch()
        row.addWidget(self._state)
        row.addWidget(self._button)
        outer.addLayout(row)
        self._bar = QProgressBar()
        self._bar.setVisible(False)
        self._bar.setTextVisible(True)
        self._bar.setStyleSheet(
            "QProgressBar { border: 1px solid #d1d5db; border-radius: 4px; "
            "height: 14px; text-align: center; font-size: 11px; }"
            "QProgressBar::chunk { background-color: #0f766e; border-radius: 3px; }"
        )
        outer.addWidget(self._bar)

    @property
    def action(self):
        return self._action

    @property
    def button(self) -> QPushButton:
        return self._button

    def set_status(self, status: RequirementStatus) -> None:
        detail = f" ({status.detail})" if status.detail else ""
        if status.status in _INSTALLED_LIKE:
            self._state.setText(f"\u2713 {status.status}")
            self._state.setStyleSheet("color: #15803d; font-weight: bold;")
        elif status.status == "Missing" or status.status.endswith(" Missing"):
            self._state.setText(status.status)
            self._state.setStyleSheet("color: #b91c1c; font-weight: bold;")
        elif status.status == "Not applicable":
            self._state.setText("Not applicable")
            self._state.setStyleSheet("color: #6b7280;")
        else:
            self._state.setText(f"{status.status}{detail}")
            self._state.setStyleSheet("")
        if self._action is None:
            self._button.setText("View Details")
            self._button.setEnabled(False)
        elif status.status in _INSTALLED_LIKE:
            self._button.setText("Repair")
            self._button.setEnabled(True)
        elif status.status == "Not applicable":
            self._button.setText("Download")
            self._button.setEnabled(False)
        else:
            self._button.setText("Download")
            self._button.setEnabled(True)

    def set_progress(self, percent: int, text: str) -> None:
        self._bar.setVisible(True)
        if percent >= 0:
            self._bar.setRange(0, 100)
            self._bar.setValue(max(0, min(100, percent)))
        else:
            # Indeterminate: the installer is working but reports no
            # measurable total. Honest "working" state, not a fake %.
            self._bar.setRange(0, 0)
        self._state.setText(text)
        self._state.setStyleSheet("")

    def finish(self, ok: bool, message: str) -> None:
        self._bar.setVisible(False)
        if not ok:
            self._state.setText(f"Failed: {message[:80]}")
            self._state.setStyleSheet("color: #b91c1c; font-weight: bold;")


class _InstallWorker(QObject):
    """Run one install action on a worker thread, streaming real progress.

    The action receives a ``progress`` callback ``(percent, text)`` and
    must call it from real download/install output only — never with a
    made-up percentage. ``percent`` is 0-100 when the installer reports
    a measurable amount, or -1 while it is working with no measurable
    total (indeterminate bar, honest "working" text).
    """

    finished = Signal(bool, str)
    progress = Signal(int, str)

    def __init__(self, action: Callable[[Callable[[int, str], None]], tuple[bool, str]]) -> None:
        super().__init__()
        self.action = action

    @Slot()
    def run(self) -> None:
        try:
            success, message = self.action(self._emit_progress)
            self.finished.emit(success, message)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self.finished.emit(False, str(exc))

    def _emit_progress(self, percent: int, text: str) -> None:
        self.progress.emit(percent, text)


def _streaming_installer_progress(progress_cb: Callable[[int, str], None]):
    """Return an on_output callback that reports real installer progress."""
    def _on_output(segment: str) -> None:
        parsed = _parse_download_progress(segment)
        if parsed is not None:
            percent, label = parsed
            progress_cb(percent, f"Downloading\u2026 {label}")
    return _on_output


class SystemRequirementsPanel(QGroupBox):
    """Full downloads panel for the Downloads section.

    Every row is a missing/downloadable item with its own Download
    button and a progress bar underneath that shows the REAL download
    progress (percent / MB downloaded of total) parsed from the
    installer's own output. A finished download auto-installs (the
    install is part of the same action — no second click) and the row
    then shows a green tick + "Installed". Installed items keep the
    tick and offer Repair. Progress is never faked: if the installer
    reports no measurable total, the bar is indeterminate with honest
    "working" text instead of an invented percentage.
    """

    all_installed_changed = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__("System Requirements & Downloads", parent)
        self._threads: list[QThread] = []
        self._workers: list[_InstallWorker] = []
        self._rows: dict[str, _DownloadRow] = {}
        self._refreshers: dict[str, Callable[[], RequirementStatus]] = {}
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self._add_row(layout, "Chromium Browser",
                      lambda cb, b="chromium": self._install_browser(b, cb),
                      lambda: RequirementStatus("Chromium Browser", "Installed" if browser_installation_status().get("chromium", False) else "Missing"))
        self._add_row(layout, "Firefox Browser",
                      lambda cb, b="firefox": self._install_browser(b, cb),
                      lambda: RequirementStatus("Firefox Browser", "Installed" if browser_installation_status().get("firefox", False) else "Missing"))
        self._add_row(layout, "Python Runtime", None, runtime_status)
        self._add_row(layout, "Required Libraries", self._install_libraries,
                      self._library_summary)
        for package in package_status():
            self._add_row(
                layout,
                f"Library: {package.name}",
                lambda cb, name=package.name: self._install_package(name, cb),
                lambda name=package.name: next(
                    (item for item in package_status() if item.name == name),
                    RequirementStatus(name, "Missing"),
                ),
            )
        self._add_row(layout, "Microsoft Visual C++ Runtime", self._install_vcredist,
                      vcredist_status)
        self.refresh()

    def _add_row(self, layout: QVBoxLayout, name: str,
                 action: Optional[Callable[[Callable[[int, str], None]], tuple[bool, str]]],
                 refresher: Callable[[], RequirementStatus]) -> None:
        row = _DownloadRow(name, action, self)
        if action is not None:
            row.button.clicked.connect(lambda: self._start_action(row))
        layout.addWidget(row)
        self._rows[name] = row
        self._refreshers[name] = refresher

    def _library_summary(self) -> RequirementStatus:
        missing = [item.name for item in package_status() if item.status == "Missing"]
        return RequirementStatus("Required Libraries", f"{len(missing)} Missing" if missing else "Installed")

    def _install_browser(self, browser: str, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
        result = install_missing_browsers_streaming(
            (browser,), _streaming_installer_progress(progress_cb)
        )
        ok = result.returncode == 0 and browser_installation_status().get(browser, False)
        if ok:
            return True, f"{browser.title()} is ready."
        detail = (result.stdout or "").strip().splitlines()
        return False, detail[-1][:120] if detail else f"{browser.title()} installation failed."

    def _install_libraries(self, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
        missing = [item.name for item in package_status() if item.status == "Missing"]
        if not missing:
            return True, "All required libraries are installed."
        pinned = _pinned_requirements()
        specs = [pinned.get(name.lower(), name) for name in missing]
        result = run_command_streaming(
            [sys.executable, "-m", "pip", "install", *specs],
            _streaming_installer_progress(progress_cb),
        )
        still_missing = [item.name for item in package_status() if item.status == "Missing"]
        if result.returncode == 0 and not still_missing:
            return True, "All required libraries are installed."
        detail = (result.stdout or "").strip().splitlines()
        return False, (detail[-1][:120] if detail else "Library installation failed.")

    def _install_package(self, package: str, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
        # Install the version pinned in requirements.txt, not latest.
        # (No --upgrade: upgrading past the pinned version can break the app.)
        spec = _pinned_requirements().get(package.lower(), package)
        result = run_command_streaming(
            [sys.executable, "-m", "pip", "install", spec],
            _streaming_installer_progress(progress_cb),
        )
        try:
            version = importlib.metadata.version(package)
            importlib.import_module({"python-dateutil": "dateutil"}.get(package, package))
            return result.returncode == 0, f"{package} {version} is available."
        except (ImportError, importlib.metadata.PackageNotFoundError):
            detail = (result.stdout or "").strip().splitlines()
            return False, (detail[-1][:120] if detail else f"{package} could not be verified.")

    def _install_vcredist(self, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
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
        def _report(block_num: int, block_size: int, total_size: int) -> None:
            if total_size > 0:
                downloaded = block_num * block_size
                percent = min(100, int(downloaded * 100 / total_size))
                progress_cb(
                    percent,
                    f"Downloading\u2026 {downloaded / 1_000_000:.1f} MB of "
                    f"{total_size / 1_000_000:.1f} MB",
                )
            else:
                progress_cb(-1, "Downloading\u2026")

        urllib.request.urlretrieve(
            "https://aka.ms/vs/17/release/vc_redist.x64.exe", target, reporthook=_report
        )
        if target.stat().st_size < 1_000_000 or target.read_bytes()[:2] != b"MZ":
            target.unlink(missing_ok=True)
            return False, "Downloaded Visual C++ installer failed verification."
        progress_cb(-1, "Installing\u2026")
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

    def _start_action(self, row: _DownloadRow) -> None:
        if any(thread.isRunning() for thread in self._threads):
            return
        for other in self._rows.values():
            other.button.setEnabled(False)
        thread = QThread(self)
        worker = _InstallWorker(row.action)
        worker.moveToThread(thread)
        worker.progress.connect(row.set_progress)
        worker.finished.connect(lambda ok, message: self._action_finished(ok, message, row, thread, worker))
        thread.started.connect(worker.run)
        self._threads.append(thread)
        self._workers.append(worker)
        thread.start()

    def _action_finished(self, ok: bool, message: str, row: _DownloadRow,
                         thread: QThread, worker: _InstallWorker) -> None:
        row.finish(ok, message)
        thread.quit()
        thread.deleteLater()
        if thread in self._threads:
            self._threads.remove(thread)
        if worker in self._workers:
            self._workers.remove(worker)
        self.refresh()

    def refresh(self) -> None:
        for name, row in self._rows.items():
            row.set_status(self._refreshers[name]())
        browsers = browser_installation_status()
        self.all_installed_changed.emit(all(browsers.values()))


class BrowserComponentsPanel(QGroupBox):
    """Required browser components with a Download button per item.

    Shown in the missing-browsers start-up dialog (not on a page — the
    full downloads live in the Downloads section). Every download runs
    the real Playwright installer through
    ``install_missing_browsers_streaming`` and reports its real
    progress under the row — never a fake success. Reuses the same
    worker/thread pattern as SystemRequirementsPanel.
    """

    all_installed_changed = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__("Required Components", parent)
        self._threads: list[QThread] = []
        self._workers: list[_InstallWorker] = []
        self._rows: dict[str, _DownloadRow] = {}
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        note = QLabel("The bot needs these browsers to run. Download each missing one below.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #6b7280; font-size: 11px;")
        layout.addWidget(note)
        for browser in SUPPORTED_BROWSERS:
            row = _DownloadRow(
                f"{browser.title()} Browser",
                lambda cb, b=browser: self._install_browser(b, cb),
                self,
            )
            row.button.clicked.connect(lambda _checked=False, r=row: self._start_download(r))
            layout.addWidget(row)
            self._rows[browser] = row
        self.refresh()

    def missing_browsers(self) -> list[str]:
        return [name for name, installed in browser_installation_status().items() if not installed]

    def all_installed(self) -> bool:
        return not self.missing_browsers()

    def refresh(self) -> None:
        browsers = browser_installation_status()
        busy = any(thread.isRunning() for thread in self._threads)
        for browser in SUPPORTED_BROWSERS:
            installed = browsers.get(browser, False)
            self._rows[browser].set_status(
                RequirementStatus(browser, "Installed" if installed else "Missing")
            )
            if busy:
                self._rows[browser].button.setEnabled(False)
        self.all_installed_changed.emit(all(browsers.values()))

    def _start_download(self, row: _DownloadRow) -> None:
        if any(thread.isRunning() for thread in self._threads):
            return
        for other in self._rows.values():
            other.button.setEnabled(False)
        thread = QThread(self)
        worker = _InstallWorker(row.action)
        worker.moveToThread(thread)
        worker.progress.connect(row.set_progress)
        worker.finished.connect(
            lambda ok, message: self._download_finished(ok, message, row, thread, worker)
        )
        thread.started.connect(worker.run)
        self._threads.append(thread)
        self._workers.append(worker)
        thread.start()

    def _install_browser(self, browser: str, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
        result = install_missing_browsers_streaming(
            (browser,), _streaming_installer_progress(progress_cb)
        )
        ok = result.returncode == 0 and browser_installation_status().get(browser, False)
        if ok:
            return True, f"{browser.title()} is ready."
        detail = (result.stdout or "").strip().splitlines()
        return False, detail[-1][:120] if detail else f"{browser.title()} installation failed."

    def _download_finished(self, ok: bool, message: str, row: _DownloadRow,
                           thread: QThread, worker: _InstallWorker) -> None:
        row.finish(ok, message)
        thread.quit()
        thread.deleteLater()
        if thread in self._threads:
            self._threads.remove(thread)
        if worker in self._workers:
            self._workers.remove(worker)
        self.refresh()
