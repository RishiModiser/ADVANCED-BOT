"""Modern Humanex Bot activation dialog."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot, QTimer
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from license_client import LicenseClient, LicenseConfigurationError, LicenseResult, SecureActivationStore


_FALLBACK_APP_VERSION = "5.2.1"


def _load_app_version() -> str:
    """Read the app version from version.json (single source of truth).

    Falls back to the pinned version when the file is missing or unreadable.
    """
    try:
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        data = json.loads((base / "version.json").read_text(encoding="utf-8"))
        version = str(data.get("version", "")).strip()
        return version or _FALLBACK_APP_VERSION
    except Exception:
        return _FALLBACK_APP_VERSION


class _VerificationWorker(QObject):
    finished = Signal(object)

    def __init__(self, client: LicenseClient, key: str) -> None:
        super().__init__()
        self.client = client
        self.key = key

    @Slot()
    def run(self) -> None:
        try:
            result = self.client.verify(self.key)
        except Exception:
            # Full sweep B7: catch-all, matching _BrowserSetupWorker —
            # a malformed server response can raise http.client
            # exceptions that are not OSError, and an uncaught raise
            # here means finished is never emitted and the dialog
            # wedges in "Verifying..." forever with no Retry.
            result = LicenseResult("error", False, "License verification failed. Please retry.")
        self.finished.emit(result)


class ActivationDialog(QDialog):
    """Block startup until the existing PHP license service authorizes a key."""

    def __init__(
        self,
        parent=None,
        logo_path: Optional[Path] = None,
        icon_path: Optional[Path] = None,
        license_config_path: Optional[Path] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"HumanexBot v{_load_app_version()} - Activation Required")
        self.setWindowIcon(QIcon(str(icon_path))) if icon_path and icon_path.exists() else None
        self.setModal(True)
        # Full sweep B13: minimum size, not fixed — with large system
        # fonts / text scaling the stacked labels and buttons can need
        # more than 520 px height, and a fixed size clipped them.
        self.setMinimumSize(460, 520)
        self._license_config_path = license_config_path
        self._thread: Optional[QThread] = None
        self._worker: Optional[_VerificationWorker] = None
        # Expiry of the last verified key (D2, P2): main() reads this
        # to show "Licensed until ..." on the sidebar chip.
        self.verified_expires_at = None
        # Set when the user asks for a different key while a
        # verification is in flight — its result is then ignored.
        self._ignore_verification = False
        # True while the stop of an in-flight verification has already
        # been requested (full sweep B12): quit+wait runs at most once
        # per verification, even if both closeEvent and reject fire.
        self._verification_stop_requested = False
        # True while the "✓ Verified" success state is on screen
        # (700ms window before accept) — blocks a re-verify click.
        self._success_shown = False
        self._store = SecureActivationStore()
        self._client: Optional[LicenseClient] = None
        self._build_ui(logo_path)
        self.resize(460, 520)
        try:
            self._client = LicenseClient(config_path=license_config_path)
        except LicenseConfigurationError as exc:
            self._set_error(str(exc))
            self._set_busy(False)
            # Full sweep B6: offer a way out instead of a dead-end
            # dialog — the button deletes the broken config and falls
            # back to the production license server.
            self.reset_license_button.setVisible(True)
            return
        saved = self._client.saved_activation(self._store)
        if saved:
            self.key_input.setText(str(saved["license_key"]))
            self._set_busy(True, "Verifying saved activation...")
            self._start_verification(str(saved["license_key"]))

    def _build_ui(self, logo_path: Optional[Path]) -> None:
        self.setStyleSheet(
            """
            QDialog { background: #f8fafc; color: #1f2937; border-top: 4px solid #0f766e; }
            QLabel#eyebrow { color: #0f766e; font-size: 11px; letter-spacing: 1px; }
            QLabel#title { color: #1f2937; font-size: 24px; font-weight: 700; }
            QLabel#status { color: #6b7280; font-size: 12px; }
            QLineEdit {
                background: #ffffff; color: #1f2937; border: 1px solid #cbd5e1;
                border-radius: 10px; padding: 13px; font-size: 14px;
            }
            QLineEdit:focus { border: 1px solid #0f766e; background: #f0fdfa; }
            QLineEdit:disabled { background: #f1f5f9; color: #94a3b8; }
            QPushButton:focus { outline: none; border: 2px solid #0b4f4a; }
            QPushButton {
                background: #0f766e; color: #ffffff; border: 0; border-radius: 10px;
                padding: 12px 18px; font-weight: 700; min-width: 100px;
            }
            QPushButton:hover { background: #0d5c56; }
            QPushButton:pressed { background: #0b4f4a; }
            QPushButton:disabled { background: #e5e7eb; color: #9ca3af; }
            QPushButton#toggle { background: transparent; color: #0f766e; min-width: 65px; padding: 4px; }
            QPushButton#toggle:hover { background: #e6f4f2; }
            QProgressBar { background: #e2e8f0; border: 0; border-radius: 4px; }
            QProgressBar::chunk { background: #0f766e; border-radius: 4px; }
            """
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(38, 28, 38, 30)
        layout.setSpacing(14)
        if logo_path and logo_path.exists():
            logo = QLabel()
            logo.setPixmap(QPixmap(str(logo_path)).scaled(96, 96, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            logo.setAlignment(Qt.AlignCenter)
            layout.addWidget(logo)
        eyebrow = QLabel(f"HUMANEXBOT  •  VERSION {_load_app_version()}")
        eyebrow.setObjectName("eyebrow")
        eyebrow.setAlignment(Qt.AlignCenter)
        layout.addWidget(eyebrow)
        title = QLabel("Activate your application")
        title.setObjectName("title")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)
        self.status_label = QLabel("Enter your license key to continue.")
        self.status_label.setObjectName("status")
        self.status_label.setWordWrap(True)
        self.status_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.status_label)
        field_row = QHBoxLayout()
        self.key_input = QLineEdit()
        self.key_input.setPlaceholderText("Enter your license key")
        self.key_input.setEchoMode(QLineEdit.Password)
        self.key_input.textChanged.connect(self._update_button)
        self.key_input.returnPressed.connect(self._activate)
        field_row.addWidget(self.key_input)
        self.toggle_button = QPushButton("Show")
        self.toggle_button.setObjectName("toggle")
        self.toggle_button.clicked.connect(self._toggle_key)
        field_row.addWidget(self.toggle_button)
        layout.addLayout(field_row)
        self.activate_button = QPushButton("Activate")
        self.activate_button.clicked.connect(self._activate)
        layout.addWidget(self.activate_button)
        self.retry_button = QPushButton("Retry")
        self.retry_button.setObjectName("toggle")
        self.retry_button.clicked.connect(self._activate)
        self.retry_button.setVisible(False)
        layout.addWidget(self.retry_button)
        # Full sweep B6: only shown when the license configuration
        # itself is broken — deletes license_config.json and falls
        # back to the production license server.
        self.reset_license_button = QPushButton("Reset license settings")
        self.reset_license_button.setObjectName("toggle")
        self.reset_license_button.clicked.connect(self._reset_license_config)
        self.reset_license_button.setVisible(False)
        layout.addWidget(self.reset_license_button)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedHeight(3)
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        # DPAPI footer (D11): says where the key lives, so the
        # auto-activate on the next launch is not a mystery.
        storage_info = QLabel(
            'Key stored encrypted on this device (Windows DPAPI) — '
            'it is only sent to the license server to verify.'
        )
        storage_info.setAlignment(Qt.AlignCenter)
        storage_info.setWordWrap(True)
        storage_info.setStyleSheet('color: #6b7280; font-size: 11px;')
        layout.addWidget(storage_info)
        # "Use a different key" (D11): stops any in-flight
        # verification, clears the saved key and returns to a fresh
        # entry — the saved activation never silently re-verifies
        # after the user asks for a different key.
        self.different_key_button = QPushButton('Use a different key')
        self.different_key_button.setObjectName('toggle')
        self.different_key_button.setVisible(False)
        self.different_key_button.clicked.connect(self._use_different_key)
        layout.addWidget(self.different_key_button, alignment=Qt.AlignCenter)
        layout.addStretch(1)
        self._update_button()

    def _toggle_key(self) -> None:
        visible = self.key_input.echoMode() == QLineEdit.Normal
        self.key_input.setEchoMode(QLineEdit.Password if visible else QLineEdit.Normal)
        self.toggle_button.setText("Show" if visible else "Hide")

    def _update_button(self) -> None:
        enabled = (
            bool(self.key_input.text().strip())
            and self._thread is None
            and not getattr(self, '_success_shown', False)
        )
        self.activate_button.setEnabled(enabled)
        self.retry_button.setEnabled(enabled)

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self.key_input.setEnabled(not busy)
        self.toggle_button.setEnabled(not busy)
        self.activate_button.setText("Verifying..." if busy else "Activate")
        self.progress.setVisible(busy)
        if busy:
            self.retry_button.setVisible(False)
        # Full sweep B11: only enable Activate/Retry when no
        # verification thread is alive — _set_busy(False) used to
        # enable them while a stale thread was still running, so the
        # button looked live but _activate silently swallowed the click.
        # _verification_thread_finished re-enables via _update_button
        # once the thread is really gone.
        can_activate = (
            not busy
            and self._client is not None
            and self._thread is None
            and bool(self.key_input.text().strip())
        )
        self.activate_button.setEnabled(can_activate)
        self.retry_button.setEnabled(can_activate)
        if message:
            self._set_status(message, error=False)

    def _set_status(self, message: str, error: bool) -> None:
        self.status_label.setText(message)
        self.status_label.setStyleSheet("color: #dc2626;" if error else "")

    def _set_error(self, message: str, retry: bool = False) -> None:
        self._set_status(message, error=True)
        self.retry_button.setVisible(retry)

    def _activate(self) -> None:
        if self._client is None:
            return
        if self._thread is not None:
            # Full sweep B11: say so instead of silently swallowing
            # the click while the previous verification is still alive.
            self._set_status("Still verifying the previous key — please wait…", error=False)
            return
        if getattr(self, '_success_shown', False):
            return
        key = self.key_input.text().strip()
        if not key:
            self._set_error("Enter a license key.")
            return
        self._set_busy(True, "Connecting to license server...")
        self._start_verification(key)

    def _reset_license_config(self) -> None:
        """Delete a broken license_config.json and use the production server (B6)."""
        path = getattr(self, '_license_config_path', None)
        if path is not None:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                self._set_error(f"Could not delete the license configuration file: {path}")
                return
        try:
            self._client = LicenseClient()
        except LicenseConfigurationError as exc:
            self._set_error(str(exc))
            return
        self.reset_license_button.setVisible(False)
        self._set_status(
            "License settings reset to the default server. "
            "Enter your license key to continue.",
            error=False,
        )
        self._update_button()
        saved = self._client.saved_activation(self._store)
        if saved:
            self.key_input.setText(str(saved["license_key"]))
            self._set_busy(True, "Verifying saved activation...")
            self._start_verification(str(saved["license_key"]))

    def _stop_verification_thread(self) -> None:
        """Quit + wait the verification thread before the dialog goes away (B12).

        Destroying a running QThread aborts the process with
        "QThread: Destroyed while thread is still running". quit()
        cannot interrupt the worker's blocking network call, so the
        wait is bounded (5 s): the common case — a verify that is
        nearly done — exits cleanly, and a still-blocked worker is at
        most left behind instead of aborting teardown.
        """
        thread = self._thread
        if thread is None or getattr(self, '_verification_stop_requested', False):
            return
        self._verification_stop_requested = True
        self._ignore_verification = True
        try:
            running = thread.isRunning()
        except RuntimeError:
            return
        if running:
            thread.quit()
            thread.wait(5000)

    def reject(self) -> None:
        self._stop_verification_thread()
        super().reject()

    def closeEvent(self, event) -> None:
        self._stop_verification_thread()
        super().closeEvent(event)

    def _start_verification(self, key: str) -> None:
        if self._client is None:
            return
        self._verification_stop_requested = False
        self._thread = QThread(self)
        self._worker = _VerificationWorker(self._client, key)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.finished.connect(self._verification_finished)
        self._worker.finished.connect(self._thread.quit)
        self._thread.finished.connect(self._verification_thread_finished)
        self._thread.start()

    @Slot(object)
    def _verification_finished(self, result: LicenseResult) -> None:
        if getattr(self, '_ignore_verification', False):
            # The user pressed "Use a different key" while this
            # verification was in flight — consume the flag and do
            # nothing with the stale result (it must not re-accept).
            self._ignore_verification = False
            self._set_busy(False)
            return
        if result.status == "valid":
            try:
                self._store.save({
                    "license_key": self._worker.key if self._worker else "",
                    "device_id": self._client.identity.device_id if self._client else "",
                    "expires_at": result.expires_at,
                })
            except (OSError, RuntimeError, ValueError):
                self._set_error("License was verified, but could not be saved securely. Please retry.")
                self._set_busy(False)
                return
            self._set_busy(False)
            # Remember the expiry for the sidebar chip (D2) and show
            # the verification instead of vanishing instantly (D11).
            # A missing/odd expiry shows the check line without a date.
            self.verified_expires_at = result.expires_at
            self._success_shown = True
            self.activate_button.setEnabled(False)
            self.activate_button.setText('✓ Verified')
            self.different_key_button.setVisible(True)
            expiry_text = ''
            if result.expires_at:
                _match = re.match(r"(\d{4}-\d{2}-\d{2})", str(result.expires_at).strip())
                if _match:
                    expiry_text = f'\nValid until {_match.group(1)}'
            self._set_status(f'✓ License verified{expiry_text}', error=False)
            self.status_label.setStyleSheet('color: #15803d; font-weight: bold;')
            self._success_timer = QTimer(self)
            self._success_timer.setSingleShot(True)
            self._success_timer.timeout.connect(self.accept)
            self._success_timer.start(700)
        elif result.status == "invalid":
            self._store.clear()
            self._set_error(result.message)
            self._set_busy(False)
        else:
            self._set_error(result.message, retry=True)
            self._set_busy(False)

    def _use_different_key(self) -> None:
        """Clear the saved key and return to fresh entry (D11).

        Stops any in-flight verification (its result is then ignored
        in _verification_finished) and any pending success timer,
        clears the stored activation, and resets the dialog to a
        fresh key entry. License validation itself is untouched.
        """
        timer = getattr(self, '_success_timer', None)
        if timer is not None and timer.isActive():
            timer.stop()
        self._success_shown = False
        thread = self._thread
        if thread is not None and thread.isRunning():
            self._ignore_verification = True
            thread.quit()
            thread.wait(1000)
        self._store.clear()
        self.verified_expires_at = None
        self.key_input.clear()
        self.key_input.setEnabled(True)
        self.activate_button.setEnabled(False)
        self.activate_button.setText('Activate')
        self.progress.setVisible(False)
        self.different_key_button.setVisible(False)
        self.status_label.setStyleSheet('')
        self.status_label.setText('Enter your license key to continue.')
        self._update_button()

    @Slot()
    def _verification_thread_finished(self) -> None:
        if self._thread:
            self._thread.deleteLater()
        self._thread = None
        self._worker = None
        if self.isVisible():
            self._update_button()
