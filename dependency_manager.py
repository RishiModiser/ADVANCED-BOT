"""Non-blocking system requirement detection and installation helpers."""

from __future__ import annotations

import ctypes
import importlib
import importlib.metadata
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import traceback
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional

from PySide6.QtCore import QObject, QThread, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QLabel, QPushButton, QProgressBar, QVBoxLayout, QWidget

from app_runtime import (
    ORBITA_MAJOR_CANDIDATES,
    ORBITA_WINDOWS_DOWNLOAD_URL,
    SUPPORTED_BROWSERS,
    app_data_path,
    browser_health,
    browser_health_details,
    browser_installation_status,
    install_missing_browsers_streaming,
    orbita_browser_path,
    orbita_browser_root,
    orbita_installation_status,
    resource_path,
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
    # Sweep B1: in the frozen build requirements.txt lives in _MEIPASS
    # (bundled via humanexbot_v5.spec datas), not next to __file__.
    requirements_file = None
    for _candidate in (resource_path("requirements.txt"),
                       Path(__file__).resolve().parent / "requirements.txt"):
        if _candidate.is_file():
            requirements_file = _candidate
            break
    if requirements_file is None:
        return pinned
    try:
        for line in requirements_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "==" in line:
                name, version = line.split("==", 1)
                pinned[name.strip().lower()] = f"{name.strip()}=={version.strip()}"
    except OSError:
        # Unreadable requirements file — no pins known; the check proceeds unconstrained.
        pass
    return pinned


# Sweep B3: downloads must have a timeout. urllib.request.urlretrieve
# takes no timeout, so downloads go through urlopen() with chunked reads
# instead — a stalled connection raises TimeoutError (a failed download
# with an error + Retry) instead of hanging the worker thread forever.
_DOWNLOAD_TIMEOUT_SECONDS = 300


def _download_url(url: str, target: Path, reporthook=None,
                  timeout: int = _DOWNLOAD_TIMEOUT_SECONDS) -> None:
    """Download *url* to *target* with a timeout, reporting progress.

    Raises HTTPError / URLError / OSError / TimeoutError like urlretrieve
    did, so existing callers' except clauses keep working.

    GoLogin restructure: a connection that drops cleanly used to look
    like a success (read() returns b"" on a truncated file), and the
    failure only surfaced later as a confusing verification error —
    after the user waited through a full download. Two fixes: (1) if
    the server reports a Content-Length, the received byte count must
    match it exactly, or IOError is raised; (2) a partial file left by
    a failed attempt is resumed with a Range request instead of
    re-downloaded from scratch (Orbita is a ~400 MB zip — re-fetching
    it on every Retry is painful on a flaky connection). A server that
    ignores Range (HTTP 200 instead of 206) restarts the download; a
    416 restarts it too. Any size mismatch after the transfer raises,
    so a resumed file can never silently pass as complete. Callers
    must NOT delete the target on a network error (the partial is
    what the next Retry resumes); they still delete it when the bytes
    fail verification (wrong content, not just incomplete).
    """
    existing = target.stat().st_size if target.is_file() else 0
    for _attempt in range(2):
        request = urllib.request.Request(url, headers={"User-Agent": "HumanexBot"})
        resume_from = existing if _attempt == 0 else 0
        if resume_from > 0:
            request.add_header("Range", f"bytes={resume_from}-")
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and resume_from > 0:
                # Range unsatisfiable (server file changed/shorter) —
                # drop the partial file and restart from scratch.
                target.unlink(missing_ok=True)
                existing = 0
                continue
            raise
        with response:
            total_header = response.headers.get("Content-Length")
            total_size = (
                int(total_header)
                if total_header and total_header.isdigit() else -1
            )
            status = getattr(response, "status", 200)
            if status == 206 and resume_from > 0:
                downloaded = resume_from
                mode = "ab"
                content_range = response.headers.get("Content-Range", "")
                # "bytes 100-199/1000" — the total is after the slash.
                if "/" in content_range:
                    _total = content_range.rsplit("/", 1)[-1]
                    if _total.isdigit():
                        total_size = int(_total)
                elif total_size >= 0:
                    total_size = total_size + resume_from
            else:
                # Fresh download (or the server ignored Range and sent
                # the whole file) — never append a full response to a
                # stale partial.
                downloaded = 0
                mode = "wb"
            block_size = 1024 * 1024
            with open(target, mode) as out:
                while True:
                    chunk = response.read(block_size)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    if reporthook is not None:
                        reporthook(max(1, downloaded // block_size), block_size, total_size)
            if total_size >= 0 and downloaded != total_size:
                raise IOError(
                    f"Download incomplete: received {downloaded} of "
                    f"{total_size} bytes — check your connection and Retry.")
            return
    raise IOError("Download incomplete — check your connection and Retry.")


# Quick fix (c): two Downloads rows can run pip at the same time
# ("Required Libraries" + one "Library: ..." row, or "Download all
# missing"). On Windows the second pip fails with file-in-use errors
# while the first one is installing into the same site-packages, so
# serialize pip installs across worker threads. The lock is only ever
# held for one bounded pip run (run_command_streaming returns after
# its 300 s inactivity deadline at the latest), and only worker
# threads take it — never the GUI thread — so it cannot freeze the UI.
_PIP_INSTALL_LOCK = threading.Lock()


def _run_pip_install(args: list[str],
                     progress_cb: Callable[[int, str], None],
                     ) -> subprocess.CompletedProcess[str]:
    """Run one pip command, serialized against other Downloads rows.

    If another row's pip install is already running, this row reports
    "Waiting for another install to finish…" until its turn comes
    instead of racing it over the same site-packages.
    """
    if not _PIP_INSTALL_LOCK.acquire(blocking=False):
        progress_cb(-1, "Waiting for another install to finish\u2026")
        _PIP_INSTALL_LOCK.acquire()
    try:
        return run_command_streaming(
            [sys.executable, "-m", "pip", *args],
            _streaming_installer_progress(progress_cb),
        )
    finally:
        _PIP_INSTALL_LOCK.release()


@dataclass(frozen=True)
class RequirementStatus:
    name: str
    status: str
    detail: str = ""


def _version_tuple(version: str) -> tuple:
    """Numeric tuple for a version string ('6.11.1' -> (6, 11, 1)).

    Non-numeric segments contribute 0, so '1.48.0rc1' compares below
    '1.48.0'. Only used to decide newer/older/equal against a pin —
    never for display. No new dependency (no packaging import).
    """
    parts = []
    for piece in re.split(r"[.\-+_]", str(version)):
        match = re.match(r"(\d+)", piece)
        parts.append(int(match.group(1)) if match else 0)
    return tuple(parts) if parts else (0,)


def package_status() -> list[RequirementStatus]:
    result = []
    pinned = _pinned_requirements()
    for requirement in REQUIRED_PACKAGES:
        module_name = {"python-dateutil": "dateutil"}.get(requirement, requirement)
        try:
            version = importlib.metadata.version(requirement)
        except importlib.metadata.PackageNotFoundError:
            # GoLogin restructure: in the frozen app a library can be
            # bundled (importable) while its dist-info metadata is not
            # collected — that is Installed, not Missing. Only a failed
            # import is Missing/Broken.
            version = None
        try:
            importlib.import_module(module_name)
        except ImportError:
            result.append(RequirementStatus(requirement, "Missing"))
            continue
        except Exception as exc:
            # Sweep B6: a corrupt install whose __init__ raises (e.g.
            # ValueError) is Broken — it must not propagate out of the
            # Downloads worker thread and strand the row.
            result.append(RequirementStatus(
                requirement, "Broken", f"import failed: {exc}"))
            continue
        if version is None:
            result.append(RequirementStatus(
                requirement, "Installed", "bundled (version unknown)"))
            continue
        # Semantic comparison (Round 12): a NEWER-than-pinned version
        # is Installed — it works, and Repair would only downgrade it.
        # Only an OLDER version is Broken (Repair upgrades to the pin).
        # The pin in requirements.txt stays the install target for
        # genuinely missing packages.
        pinned_spec = pinned.get(requirement.lower(), "")
        pinned_version = pinned_spec.split("==", 1)[1] if "==" in pinned_spec else ""
        if pinned_version and _version_tuple(version) < _version_tuple(pinned_version):
            result.append(RequirementStatus(
                requirement, "Broken",
                f"installed {version}, pinned {pinned_version}",
            ))
        elif pinned_version and _version_tuple(version) > _version_tuple(pinned_version):
            result.append(RequirementStatus(
                requirement, "Installed",
                f"installed {version}, pinned {pinned_version}",
            ))
        else:
            result.append(RequirementStatus(requirement, "Installed", version))
    return result


def runtime_status() -> RequirementStatus:
    if getattr(sys, "frozen", False):
        return RequirementStatus("Python Runtime", "Bundled", sys.version.split()[0])
    # GoLogin restructure: the Downloads section promises the
    # *compatible* version — a source install on an unsupported
    # Python (older than 3.8, or 3.14+ which build.bat rejects) is
    # Broken, not Installed, so the row says so instead of looking
    # healthy while the app cannot run properly on it.
    version_info = sys.version_info[:2]
    if version_info < (3, 8) or version_info > (3, 13):
        return RequirementStatus(
            "Python Runtime", "Broken",
            f"Python {sys.version.split()[0]} is not supported — use 3.8–3.13",
        )
    return RequirementStatus("Python Runtime", "Installed", sys.version.split()[0])


def vcredist_status() -> RequirementStatus:
    if platform.system() != "Windows":
        return RequirementStatus("Microsoft Visual C++ Runtime", "Not applicable")
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    dlls = ("vcruntime140.dll", "msvcp140.dll")
    present = [name for name in dlls if (system_root / "System32" / name).exists()]
    if len(present) == len(dlls):
        return RequirementStatus("Microsoft Visual C++ Runtime", "Installed")
    if present:
        # One DLL present, the other missing: a partial install, not a
        # healthy one. The old any() check called this Installed.
        return RequirementStatus(
            "Microsoft Visual C++ Runtime", "Partial",
            f"only {', '.join(present)} found",
        )
    return RequirementStatus("Microsoft Visual C++ Runtime", "Missing")


def orbita_status() -> RequirementStatus:
    """Status of the bot's own Orbita copy (Downloads section item).

    Installed = chrome.exe exists in the bot's Orbita folder AND reports
    its version; Broken = the file exists but cannot run; Missing = not
    downloaded yet. Never looks in any GoLogin folder.
    """
    state = orbita_installation_status()
    if state == "installed":
        return RequirementStatus("Orbita Browser", "Installed", str(orbita_browser_path()))
    if state == "broken":
        return RequirementStatus(
            "Orbita Browser", "Broken",
            "chrome.exe present but does not run — Repair re-downloads it",
        )
    return RequirementStatus("Orbita Browser", "Missing")


def _authenticode_signer_subject(path: Path) -> Optional[str]:
    """Return the signer subject of *path*'s Authenticode signature, or None.

    The signature must verify (WinVerifyTrust, valid chain to a trusted
    root) - an unsigned file, a tampered file, or an untrusted chain
    returns None. The subject is the signing certificate's display
    name (e.g. "Microsoft Corporation"). Windows only; returns None on
    any other platform and on any error (fail closed). No online
    revocation check is done, so this works offline. Callers compare
    the subject to the expected publisher (substring, case-insensitive)
    so a publisher rename is diagnosable from the returned subject.
    """
    if platform.system() != "Windows":
        return None
    try:
        wintrust = ctypes.windll.wintrust
        crypt32 = ctypes.windll.crypt32

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class _WinTrustFileInfo(ctypes.Structure):
            _fields_ = [
                ("cbStruct", ctypes.c_uint32),
                ("pcwszFilePath", ctypes.c_wchar_p),
                ("hFile", ctypes.c_void_p),
                ("pgKnownSubject", ctypes.POINTER(_GUID)),
            ]

        class _WinTrustData(ctypes.Structure):
            _fields_ = [
                ("cbStruct", ctypes.c_uint32),
                ("pPolicyCallbackData", ctypes.c_void_p),
                ("pSIPClientData", ctypes.c_void_p),
                ("dwUIChoice", ctypes.c_uint32),
                ("fdwRevocationChecks", ctypes.c_uint32),
                ("dwUnionChoice", ctypes.c_uint32),
                ("pFile", ctypes.POINTER(_WinTrustFileInfo)),
                ("dwStateAction", ctypes.c_uint32),
                ("hWVTStateData", ctypes.c_void_p),
                ("pwszURLReference", ctypes.c_wchar_p),
                ("dwProvFlags", ctypes.c_uint32),
                ("dwUIContext", ctypes.c_uint32),
                ("pSignatureSettings", ctypes.c_void_p),
            ]

        # WINTRUST_ACTION_GENERIC_VERIFY_V2
        action = _GUID(0xAAC56B, 0xCD44, 0x11D0,
                       (0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))
        file_info = _WinTrustFileInfo()
        file_info.cbStruct = ctypes.sizeof(_WinTrustFileInfo)
        file_info.pcwszFilePath = str(path)
        file_info.hFile = None
        file_info.pgKnownSubject = None
        data = _WinTrustData()
        data.cbStruct = ctypes.sizeof(_WinTrustData)
        data.dwUIChoice = 2  # WTD_UI_NONE: no dialogs
        data.fdwRevocationChecks = 0  # WTD_REVOKE_NONE: works offline
        data.dwUnionChoice = 1  # WTD_CHOICE_FILE
        data.pFile = ctypes.pointer(file_info)
        data.dwStateAction = 1  # WTD_STATEACTION_VERIFY
        data.dwProvFlags = 0
        data.dwUIContext = 0  # WTD_UICONTEXT_EXECUTE
        try:
            status = wintrust.WinVerifyTrust(
                None, ctypes.byref(action), ctypes.byref(data)
            )
        finally:
            # Release the verification state (even on failure).
            data.dwStateAction = 2  # WTD_STATEACTION_CLOSE
            try:
                wintrust.WinVerifyTrust(
                    None, ctypes.byref(action), ctypes.byref(data)
                )
            except Exception:
                # Releasing the verification state is best-effort cleanup.
                pass
        if status != 0:
            return None

        # Signature is valid and trusted - read the signer certificate.
        encoding = ctypes.c_uint32(0)
        content_type = ctypes.c_uint32(0)
        format_type = ctypes.c_uint32(0)
        cert_store = ctypes.c_void_p(0)
        crypt_msg = ctypes.c_void_p(0)
        cert_context = ctypes.c_void_p(0)
        # CERT_QUERY_OBJECT_FILE=1,
        # CERT_QUERY_CONTENT_FLAG_PKCS7_SIGNED_EMBED=0x400,
        # CERT_QUERY_FORMAT_FLAG_BINARY=1
        if not crypt32.CryptQueryObject(
            1, ctypes.c_wchar_p(str(path)), 0x400, 1, 0,
            ctypes.byref(encoding), ctypes.byref(content_type),
            ctypes.byref(format_type), ctypes.byref(cert_store),
            ctypes.byref(crypt_msg), ctypes.byref(cert_context),
        ):
            return None
        try:
            if not cert_context:
                return None
            # CERT_NAME_SIMPLE_DISPLAY_TYPE=4
            size = crypt32.CertGetNameStringW(
                cert_context, 4, 0, None, None, 0
            )
            if size <= 1:
                return None
            buffer = ctypes.create_unicode_buffer(size)
            if crypt32.CertGetNameStringW(
                cert_context, 4, 0, None, buffer, size
            ) <= 1:
                return None
            return buffer.value or None
        finally:
            if cert_context:
                crypt32.CertFreeCertificateContext(cert_context)
            if crypt_msg:
                crypt32.CryptMsgClose(crypt_msg)
            if cert_store:
                crypt32.CertCloseStore(cert_store, 0)
    except Exception:
        return None


def _safe_extract_zip(zip_ref: zipfile.ZipFile, target_dir: Path) -> None:
    """Extract *zip_ref* into *target_dir*, refusing Zip Slip.

    Every member path is resolved and required to stay inside the target
    directory; an absolute path or a '..' component raises
    zipfile.BadZipFile before anything is written. The caller treats
    that as a failed download and removes the temp directory.
    """
    target = target_dir.resolve()
    for member in zip_ref.infolist():
        resolved = (target / member.filename).resolve()
        if not resolved.is_relative_to(target):
            raise zipfile.BadZipFile(
                f"unsafe member path in archive: {member.filename!r}"
            )
    zip_ref.extractall(target_dir)


def _row_needs_download(row: "_DownloadRow") -> bool:
    """True when the row still needs downloading (GoLogin model).

    Installed / Bundled / Available rows — and rows that are Not
    applicable on this machine — are built in or already there, so
    they leave the Downloads section entirely. Anything else
    (Missing, Broken, Partial, "N Missing", "Check failed", or a
    status not yet probed) still needs downloading and stays visible.
    """
    status = getattr(row, "_current_status", None)
    return status not in _INSTALLED_LIKE and status != "Not applicable"


def _orbita_majors_to_try() -> list[int]:
    """Orbita majors to try when downloading, newest first.

    GoLogin restructure: the hard-coded candidate list rots (158 was
    already a 404 on 3 Dec 2026 while 157/156 answer HTTP 200). Try
    the listed candidates, plus a couple of majors above (in case
    GoLogin published a newer one) and a bounded window below (in
    case the list went stale) — the first major that answers HTTP 200
    wins, so this always finds the newest published major. 404s carry
    no body, so the extra probes are cheap.
    """
    candidates = list(ORBITA_MAJOR_CANDIDATES)
    majors = [m for m in (max(candidates) + 2, max(candidates) + 1) if m > 0]
    majors += candidates
    lowest = min(candidates)
    majors += [m for m in range(lowest - 1, lowest - 7, -1) if m > 0]
    ordered: list[int] = []
    for major in majors:
        if major not in ordered:
            ordered.append(major)
    return ordered


def download_orbita_browser(progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
    """Download Orbita into the bot's own folder and extract it.

    Runs on a worker thread (called from the Downloads row action).
    Tries each major in ORBITA_MAJOR_CANDIDATES in order against
    GoLogin's public Orbita download (URL verified from GoLogin's own
    public Python SDK); the first major that answers HTTP 200 wins.
    The ZIP is extracted the same way the SDK does it — first
    subfolder's contents move into orbita-browser-{major}/, so
    chrome.exe lands at the top. Progress is real (bytes downloaded
    of the server-reported total). A failed download leaves no
    half-extracted folder behind. No GoLogin app or folder is involved.
    """
    if platform.system() != "Windows":
        return False, "Orbita download is only available on Windows."
    root = orbita_browser_root()
    root.mkdir(parents=True, exist_ok=True)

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

    last_error = ""
    for major in _orbita_majors_to_try():
        url = ORBITA_WINDOWS_DOWNLOAD_URL.format(major=major)
        target = root / f"orbita-browser-temp-{major}.zip"
        extracted_dir = root / f"orbita-browser-{major}"
        temp_extract_dir = root / f"temp-extract-{major}"
        try:
            _download_url(url, target, reporthook=_report)
        except TimeoutError as exc:
            # GoLogin restructure: keep the partial file — the next
            # Retry resumes it (see _download_url) instead of
            # re-fetching a ~400 MB zip from scratch.
            return False, f"Orbita download timed out: {exc}"
        except urllib.error.HTTPError as exc:
            # 404 = this major is not published yet — try the next one.
            # Any other HTTP error is a real failure, not a missing major.
            last_error = f"Orbita {major}: HTTP {exc.code}"
            if exc.code == 404:
                target.unlink(missing_ok=True)
                continue
            return False, last_error
        except (OSError, urllib.error.URLError) as exc:
            # GoLogin restructure: keep the partial file for resume.
            return False, f"Orbita download failed: {exc}"
        # Sweep B19: read only the first 4 bytes (not the whole ~100 MB
        # archive into RAM) and delete the failed ZIP instead of leaving
        # it on disk.
        with open(target, "rb") as _fh:
            _magic = _fh.read(4)
        if target.stat().st_size < 1_000_000 or _magic != b"PK\x03\x04":
            target.unlink(missing_ok=True)
            return False, "Downloaded Orbita archive failed verification."
        # Sweep B7: extract + verify into the temp dir FIRST. The
        # currently installed Orbita is only swapped out after the new
        # copy's chrome.exe exists and its GoLogin signature verifies —
        # a failed download/extraction no longer deletes the working
        # install.
        progress_cb(-1, "Extracting\u2026")
        shutil.rmtree(temp_extract_dir, ignore_errors=True)
        temp_extract_dir.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(target, "r") as zip_ref:
                # Round 26 (G2a): safe extraction - a member with an
                # absolute path or a '..' component is rejected
                # (Zip Slip) instead of writing outside the temp dir.
                _safe_extract_zip(zip_ref, temp_extract_dir)
        except (OSError, zipfile.BadZipFile) as exc:
            shutil.rmtree(temp_extract_dir, ignore_errors=True)
            target.unlink(missing_ok=True)
            return False, f"Orbita extraction failed: {exc}"
        subfolders = [
            entry for entry in temp_extract_dir.iterdir() if entry.is_dir()
        ]
        staged_dir = subfolders[0] if subfolders else temp_extract_dir
        exe = staged_dir / "chrome.exe"
        if not exe.is_file():
            shutil.rmtree(temp_extract_dir, ignore_errors=True)
            target.unlink(missing_ok=True)
            return False, f"Orbita {major} downloaded but chrome.exe did not verify."
        # Round 26 (G2b): GoLogin publishes no SHA-256 for the Windows
        # Orbita ZIP, so verify the extracted binary's Authenticode
        # signature (subject GoLogin) before running it. Fail closed:
        # an unsigned, untrusted, or wrongly-signed binary is rejected
        # and the extracted folder is removed.
        subject = _authenticode_signer_subject(exe)
        if subject is None or "gologin" not in subject.lower():
            shutil.rmtree(temp_extract_dir, ignore_errors=True)
            target.unlink(missing_ok=True)
            detail = f" (signer: {subject})" if subject else " (unsigned or untrusted)"
            return False, (
                f"Orbita {major} downloaded but chrome.exe failed signature "
                f"verification - expected a GoLogin-signed binary{detail}."
            )
        backup_dir = root / f"orbita-browser-{major}.old"
        shutil.rmtree(backup_dir, ignore_errors=True)
        if extracted_dir.exists():
            shutil.move(str(extracted_dir), str(backup_dir))
        extracted_dir.mkdir(parents=True, exist_ok=True)
        try:
            for item in list(staged_dir.iterdir()):
                shutil.move(str(item), str(extracted_dir / item.name))
        except OSError as exc:
            shutil.rmtree(extracted_dir, ignore_errors=True)
            if backup_dir.exists():
                shutil.move(str(backup_dir), str(extracted_dir))
            shutil.rmtree(temp_extract_dir, ignore_errors=True)
            target.unlink(missing_ok=True)
            return False, f"Orbita extraction failed: {exc}"
        shutil.rmtree(temp_extract_dir, ignore_errors=True)
        target.unlink(missing_ok=True)
        if orbita_installation_status() == "installed":
            shutil.rmtree(backup_dir, ignore_errors=True)
            return True, f"Orbita {major} is ready."
        # New copy does not run — restore the previous install.
        shutil.rmtree(extracted_dir, ignore_errors=True)
        if backup_dir.exists():
            shutil.move(str(backup_dir), str(extracted_dir))
        return False, f"Orbita {major} downloaded but chrome.exe did not verify."
    return False, last_error or "No Orbita version could be downloaded."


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
        self.setObjectName('downloadRow')
        self._action = action
        # Monotonic progress: multi-file installers (pip with several
        # packages, Playwright with chromium + headless shell) report
        # a fresh 0% for each new file, which made the bar drop back
        # to 0 and climb again — read as "re-downloading the same
        # item in a loop". The bar only ever rises within one run;
        # finish() resets it for the next run.
        self._max_percent = -1
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)
        row = QHBoxLayout()
        self._label = QLabel(name)
        self._state = QLabel()
        # Round 12: a long one-line status (e.g. the Orbita install
        # path) must wrap instead of forcing the panel wider than the
        # viewport and producing a horizontal scrollbar.
        self._state.setWordWrap(True)
        # GoLogin restructure: the button starts disabled until the
        # first refresh() sets the row's real status. Before the fix,
        # a Missing/Installed row was clickable in the window between
        # construction and the first probe — and "Download all missing"
        # could start every row, including installed ones, because
        # _current_status was still unknown.
        self._button = QPushButton("Download")
        self._button.setEnabled(False)
        row.addWidget(self._label)
        row.addStretch()
        row.addWidget(self._state)
        row.addWidget(self._button)
        outer.addLayout(row)
        self._bar = QProgressBar()
        self._bar.setVisible(False)
        self._bar.setTextVisible(True)
        self._bar.setStyleSheet(
            "QProgressBar { border: 1px solid #cbd5e1; border-radius: 6px; "
            "height: 14px; text-align: center; font-size: 11px; }"
            "QProgressBar::chunk { background-color: #0f766e; border-radius: 4px; }"
        )
        outer.addWidget(self._bar)

    def mousePressEvent(self, event) -> None:
        # R19 C: click-to-highlight — clicking a row selects it
        # (light teal fill + teal left border via the 'selected'
        # dynamic property + QSS). Sibling rows are deselected so
        # exactly one row is highlighted. Clicks on the row's button
        # never reach here: QPushButton accepts its own mouse press,
        # so the Download/Repair action is never swallowed.
        parent = self.parent()
        if parent is not None:
            for sibling in parent.findChildren(_DownloadRow):
                if sibling is not self and sibling.property('selected'):
                    sibling.setProperty('selected', False)
                    sibling.style().unpolish(sibling)
                    sibling.style().polish(sibling)
                    sibling.update()
        self.setProperty('selected', True)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()
        super().mousePressEvent(event)

    @property
    def action(self):
        return self._action

    @property
    def button(self) -> QPushButton:
        return self._button

    def set_status(self, status: RequirementStatus) -> None:
        # Round 15 (D8): remember the current status so the
        # summary pill can count ready rows.
        self._current_status = status.status
        # Round 12: long details (the Orbita install path) are shortened
        # to folder + chrome.exe for display, with the full path in the
        # tooltip — an unwrapped long label forced the panel wider than
        # the viewport and produced a horizontal scrollbar.
        detail_text = status.detail or ""
        if len(detail_text) > 60 and ("\\" in detail_text or "/" in detail_text):
            parts = re.split(r"[\\/]", detail_text)
            detail_text = "\u2026/" + "/".join(parts[-2:])
        self._state.setToolTip(status.detail or "")
        detail = f" ({detail_text})" if detail_text else ""
        if status.status in _INSTALLED_LIKE:
            self._state.setText(f"\u2713 {status.status}")
            self._state.setStyleSheet("color: #15803d; font-weight: bold;")
        elif status.status == "Missing" or status.status.endswith(" Missing"):
            self._state.setText(status.status)
            self._state.setStyleSheet("color: #dc2626; font-weight: bold;")
        elif status.status == "Not applicable":
            self._state.setText("Not applicable")
            self._state.setStyleSheet("color: #6b7280;")
        else:
            self._state.setText(f"{status.status}{detail}")
            self._state.setStyleSheet("")
        # Broken/Partial items get the amber state here: the chain
        # above leaves unknown statuses unstyled, and a genuinely
        # broken item must never look like a healthy one.
        if status.status in ("Broken", "Partial") or status.status.endswith(" Broken"):
            self._state.setText(f"{status.status}{detail}")
            self._state.setStyleSheet("color: #b45309; font-weight: bold;")
        # Repair exists ONLY for a genuinely broken/partial item. A
        # healthy item shows the green tick and no action at all — the
        # old code offered Repair on every healthy row, which is why
        # users asked "repair q ha?". A missing item offers Download.
        if self._action is None:
            # Dead button (D8): Python Runtime has no detail view —
            # hiding the control is better than a greyed-out one.
            self._button.setVisible(False)
        elif status.status in _INSTALLED_LIKE:
            self._button.setVisible(False)
        elif status.status == "Not applicable":
            self._button.setText("Download")
            self._button.setEnabled(False)
            self._button.setVisible(True)
        elif status.status in ("Broken", "Partial") or status.status.endswith(" Broken"):
            self._button.setText("Repair")
            self._button.setEnabled(True)
            self._button.setVisible(True)
            self._button.setToolTip("Reinstalls this component")
        else:
            self._button.setText("Download")
            self._button.setEnabled(True)
            self._button.setVisible(True)
            self._button.setToolTip("")

    def set_progress(self, percent: int, text: str) -> None:
        self._bar.setVisible(True)
        # Round 12: hide the action button while downloading — the
        # progress bar + state text is the only visible status, so a
        # second click is impossible. finish()/refresh() restore it.
        self._button.setVisible(False)
        if percent >= 0:
            # Monotonic: never let the bar go backwards within one
            # run — a new file in a multi-file install restarts at
            # 0%, and showing that drop is what read as a loop. The
            # text below still shows the real current file/amount.
            self._max_percent = max(self._max_percent, percent)
            self._bar.setRange(0, 100)
            self._bar.setValue(max(0, min(100, self._max_percent)))
        else:
            # Indeterminate: the installer is working but reports no
            # measurable total. Honest "working" state, not a fake %.
            self._bar.setRange(0, 0)
        self._state.setText(text)
        self._state.setStyleSheet("")

    def finish(self, ok: bool, message: str) -> None:
        self._bar.setVisible(False)
        # Next run starts its progress from 0 again.
        self._max_percent = -1
        # Round 12: the button was hidden by set_progress() during the
        # download — show it again; the refresh() that follows sets the
        # correct text/enabled state for the new status.
        self._button.setVisible(True)
        if not ok:
            self._state.setText(f"Failed: {message[:80]}")
            self._state.setStyleSheet("color: #dc2626; font-weight: bold;")


def _shutdown_worker_threads(threads: list[QThread]) -> None:
    """Quit + wait worker threads so the app can exit cleanly.

    Quick fix: a QThread destroyed while still running aborts the
    app with "QThread: Destroyed while thread is still running".
    quit() asks the thread's event loop to exit once the current
    action returns; a worker stuck in a hung installer is terminated
    after the wait — the same pattern the app already uses for the
    automation thread — so the app can always exit. A terminated pip
    install can leave a half-installed package; the next launch
    re-probes it as Broken and offers Repair.
    """
    for thread in list(threads):
        try:
            if not thread.isRunning():
                continue
            thread.quit()
            if not thread.wait(3000):
                thread.terminate()
                thread.wait(3000)
        except RuntimeError:
            # Already-deleted C++ object — nothing to stop.
            pass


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
        except Exception as exc:
            # Catch-all (same as _BrowserSetupWorker in humanexbot_v5.py):
            # any other error must still emit finished, otherwise the row
            # stays stuck on "Downloading…" with no error and no Retry.
            # Sweep B6: log the traceback so a silent worker failure is
            # diagnosable from the log.
            traceback.print_exc()
            self.finished.emit(False, str(exc) or type(exc).__name__)

    def _emit_progress(self, percent: int, text: str) -> None:
        self.progress.emit(percent, text)


def _streaming_installer_progress(progress_cb: Callable[[int, str], None]):
    """Return an on_output callback that reports real installer progress."""
    def _on_output(segment: str) -> None:
        # Quick fix (c): once pip has finished downloading, it prints
        # "Installing collected packages: ..." and then works silently
        # for a while — no MB/% for _parse_download_progress to report.
        # The row used to sit at "Downloading… 4 MB of 4 MB" (100%)
        # through the whole install phase. Say Installing… instead, so
        # the label matches what is actually happening.
        lowered = segment.lower()
        if ("installing collected packages" in lowered
                or "installing build dependencies" in lowered):
            progress_cb(-1, "Installing\u2026")
            return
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
    then shows a green tick + "Installed". Healthy items show the
    green tick only, with NO action button — Repair is offered only
    when a row is genuinely Broken or Partial (tooltip: "Reinstalls
    this component"). Progress is never faked: if the installer
    reports no measurable total, the bar is indeterminate with honest
    "working" text instead of an invented percentage.
    Downloads run in parallel: several rows may download at once,
    each on its own worker thread with per-row live progress, and
    "Download all missing" starts every row that needs one.
    """

    all_installed_changed = Signal(bool)

    def __init__(self, parent=None) -> None:
        # Quick fix (a): a single "&" in a Qt widget title is a
        # mnemonic marker, not a literal ampersand — "System
        # Requirements & Downloads" rendered as "System Requirements
        # _Downloads" (the D underlined). "&&" renders a real "&".
        super().__init__("System Requirements && Downloads", parent)
        self._threads: list[QThread] = []
        self._workers: list[_InstallWorker] = []
        # Live download jobs: worker -> (row, thread). The finished
        # slot looks the job up via self.sender() (see _start_action).
        self._jobs: dict[_InstallWorker, tuple[_DownloadRow, QThread]] = {}
        self._rows: dict[str, _DownloadRow] = {}
        self._refreshers: dict[str, Callable[[], RequirementStatus]] = {}
        self._browser_row_names = {"Chromium Browser": "chromium",
                                   "Firefox Browser": "firefox"}
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        # Summary pill (D8, P2): "N of M ready" — computed in
        # refresh() from the statuses already gathered there.
        self.summary_label = QLabel('')
        self.summary_label.setAlignment(Qt.AlignCenter)
        self.summary_label.setStyleSheet(
            'color: #0f766e; font-weight: bold; font-size: 12px; '
            'background-color: #f0fdfa; border-radius: 8px; padding: 6px 10px;'
        )
        layout.addWidget(self.summary_label)
        # Parallel downloads: one button to start every missing/broken
        # item at once — each runs on its own worker thread, so they
        # download concurrently with per-row live progress.
        self.download_all_btn = QPushButton('Download all missing')
        self.download_all_btn.clicked.connect(self._download_all_missing)
        # GoLogin restructure: disabled until the first refresh() has
        # probed every row — before that, _current_status is unknown
        # and "Download all missing" would start installed rows too.
        # refresh() enables it (and hides it when nothing is missing).
        self.download_all_btn.setEnabled(False)
        layout.addWidget(self.download_all_btn)
        # GoLogin model: when every component is installed or built
        # in, the section shows this instead of an empty list of rows.
        self._empty_label = QLabel(
            '\u2713 Everything is installed \u2014 nothing to download.')
        self._empty_label.setAlignment(Qt.AlignCenter)
        self._empty_label.setStyleSheet(
            'color: #15803d; font-weight: bold; font-size: 12px;')
        self._empty_label.setVisible(False)
        layout.addWidget(self._empty_label)
        self._add_row(layout, "Chromium Browser",
                      lambda cb, b="chromium": self._install_browser(b, cb),
                      lambda: self._browser_status("Chromium Browser", "chromium"))
        self._add_row(layout, "Firefox Browser",
                      lambda cb, b="firefox": self._install_browser(b, cb),
                      lambda: self._browser_status("Firefox Browser", "firefox"))
        self._add_row(layout, "Orbita Browser", download_orbita_browser, orbita_status)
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
        # Sweep startup B5: do not probe browsers synchronously in
        # __init__ (the panel is built during init_ui, before the
        # window shows). The first refresh runs on the event loop,
        # after show().
        QTimer.singleShot(0, self.refresh)

    def _add_row(self, layout: QVBoxLayout, name: str,
                 action: Optional[Callable[[Callable[[int, str], None]], tuple[bool, str]]],
                 refresher: Callable[[], RequirementStatus]) -> None:
        row = _DownloadRow(name, action, self)
        if action is not None:
            row.button.clicked.connect(lambda: self._start_action(row))
        layout.addWidget(row)
        self._rows[name] = row
        self._refreshers[name] = refresher

    def _browser_status(self, name: str, browser: str,
                      details: Optional[Dict[str, tuple]] = None) -> RequirementStatus:
        """Real health for a Playwright browser row.

        'installed' only when the executable exists AND reports its
        version; 'broken' when it exists but cannot run (Repair
        re-installs it); 'missing' when there is no executable.
        Pass *details* (one browser_health_details() result shared by
        the whole refresh) instead of re-probing per row (startup B5).
        """
        if details is None:
            details = browser_health_details()
        state, reason = details.get(browser, ("missing", ""))
        if state == "installed":
            return RequirementStatus(name, "Installed")
        if state == "broken":
            detail = "executable present but does not run"
            if reason:
                detail += f" ({reason})"
            detail += " — Repair re-installs it"
            return RequirementStatus(name, "Broken", detail)
        return RequirementStatus(name, "Missing")

    def _library_summary(self) -> RequirementStatus:
        # Sweep B10: a Broken library (installed but older than the
        # pin) is not ready — it used to report "Installed" and count
        # towards the "N of M ready" pill while the row below said
        # "Broken — Repair".
        statuses = package_status()
        missing = [item.name for item in statuses if item.status == "Missing"]
        broken = [item.name for item in statuses if item.status == "Broken"]
        if missing or broken:
            parts = []
            if missing:
                parts.append(f"{len(missing)} Missing")
            if broken:
                parts.append(f"{len(broken)} Broken")
            return RequirementStatus("Required Libraries", ", ".join(parts))
        return RequirementStatus("Required Libraries", "Installed")

    def _install_browser(self, browser: str, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
        result = install_missing_browsers_streaming(
            (browser,), _streaming_installer_progress(progress_cb)
        )
        # Round 12: verify with the SAME probe the UI shows
        # (browser_health), not existence-only — the old test reported
        # "ready" while the next refresh flipped the row back to Broken.
        ok = result.returncode == 0 and browser_health().get(browser) == "installed"
        if ok:
            return True, f"{browser.title()} is ready."
        detail = (result.stdout or "").strip().splitlines()
        return False, detail[-1][:120] if detail else f"{browser.title()} installation failed."

    def _install_libraries(self, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
        # Sweep B10: repair Broken libraries too (upgrade to the pin),
        # not just Missing ones.
        missing = [item.name for item in package_status()
                   if item.status in ("Missing", "Broken")]
        if not missing:
            return True, "All required libraries are installed."
        if getattr(sys, "frozen", False):
            # GoLogin restructure: in the frozen app libraries are
            # bundled into the exe — `sys.executable -m pip` would just
            # re-launch the app, and installing into a system Python
            # would not repair the bundle. Reinstalling the app from
            # the setup is the repair.
            return False, (
                "Libraries are bundled with the app — reinstall "
                "HumanexBot from the setup to repair them.")
        pinned = _pinned_requirements()
        specs = [pinned.get(name.lower(), name) for name in missing]
        result = _run_pip_install(["install", *specs], progress_cb)
        still_missing = [item.name for item in package_status()
                       if item.status in ("Missing", "Broken")]
        if not still_missing:
            return True, "All required libraries are installed."
        detail = (result.stdout or "").strip().splitlines()
        return False, (detail[-1][:120] if detail else "Library installation failed.")

    def _install_package(self, package: str, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
        if getattr(sys, "frozen", False):
            # GoLogin restructure: libraries are bundled into the exe
            # in the frozen app — pip cannot repair the bundle (see
            # _install_libraries).
            return False, (
                "Libraries are bundled with the app — reinstall "
                "HumanexBot from the setup to repair them.")
        # Install the version pinned in requirements.txt, not latest.
        # (No --upgrade: upgrading past the pinned version can break the app.)
        spec = _pinned_requirements().get(package.lower(), package)
        result = _run_pip_install(["install", spec], progress_cb)
        try:
            version = importlib.metadata.version(package)
            importlib.import_module({"python-dateutil": "dateutil"}.get(package, package))
            # Sweep B9: pip can exit non-zero for an already-satisfied
            # install while the package still verifies importable —
            # that is a success, not "Failed: ... is installed."
            return True, f"{package} {version} is installed."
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
        # Official Microsoft evergreen link (aka.ms/vs/17/release) - the
        # download URL is the official one. NOTE: no SHA-256 is pinned
        # here because Microsoft does not publish a fixed hash for this
        # evergreen link (the binary is re-issued). The size + MZ checks
        # below are only a sanity check. Integrity is verified by the
        # Authenticode signature check (Round 26, G2c) before the
        # installer is executed: it must be signed by Microsoft
        # Corporation, or the download is rejected (fail closed).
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

        # Sweep B3: urlretrieve has no timeout — a stalled download
        # hung the row forever. _download_url() times out (300 s) and
        # the row shows an error + Retry.
        try:
            _download_url(
                "https://aka.ms/vs/17/release/vc_redist.x64.exe", target, reporthook=_report
            )
        except TimeoutError:
            # GoLogin restructure: keep the partial file — the next
            # Retry resumes it (see _download_url).
            return False, "Visual C++ download timed out — Retry to try again."
        except (OSError, urllib.error.URLError) as exc:
            # GoLogin restructure: keep the partial file for resume.
            return False, f"Visual C++ download failed: {exc}"
        with open(target, "rb") as _fh:
            _magic = _fh.read(2)
        if target.stat().st_size < 1_000_000 or _magic != b"MZ":
            target.unlink(missing_ok=True)
            return False, "Downloaded Visual C++ installer failed verification."
        # Round 26 (G2c): verify the Authenticode signature before
        # executing the downloaded installer. Fail closed: an unsigned,
        # untrusted, or wrongly-signed binary is deleted, never run.
        subject = _authenticode_signer_subject(target)
        if subject is None or "microsoft corporation" not in subject.lower():
            target.unlink(missing_ok=True)
            detail = f" (signer: {subject})" if subject else " (unsigned or untrusted)"
            return False, (
                "Downloaded Visual C++ installer failed signature "
                f"verification - expected a Microsoft-signed binary{detail}."
            )
        progress_cb(-1, "Installing\u2026")
        try:
            result = subprocess.run(
                [str(target), "/install", "/quiet", "/norestart"],
                capture_output=True,
                text=True,
                check=False,
                # R24 F2: a hung installer used to sit on "Installing…"
                # forever with no error and no Retry. 10 minutes, then
                # fail so the row shows an error + Retry.
                timeout=600,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return False, "Visual C++ installer timed out after 10 minutes — Retry to try again."
        # Sweep B8: pick the message from the same ok value as the
        # flag — returncode 3010 is a success that needs a reboot, and
        # the old code reported it as "Failed: ... completed."
        ok = (result.returncode in (0, 1638, 3010)
              and vcredist_status().status == "Installed")
        if ok and result.returncode == 3010:
            message = ("Microsoft Visual C++ Runtime installed — "
                       "restart Windows to finish.")
        elif ok:
            message = "Microsoft Visual C++ Runtime installation completed."
        else:
            message = (result.stderr
                       or "Microsoft Visual C++ Runtime installation failed.")
        return ok, message

    def shutdown_workers(self) -> None:
        """Stop all live download worker threads (called from closeEvent).

        Quick fix: without this, closing the app mid-download
        destroyed the panels' QThreads while they were still running
        ("QThread: Destroyed while thread is still running").
        """
        _shutdown_worker_threads(self._threads)

    def _download_all_missing(self) -> None:
        # Start a download for every row that needs one (Missing or
        # Broken, has an action, not already downloading) — each on
        # its own worker thread, so they run in parallel. Rows that
        # are already installed, not applicable, or mid-download are
        # skipped; a row that just finished flips to Installed (see
        # _action_finished) and is never restarted by this button.
        for row in self._rows.values():
            if row.action is None:
                continue
            if getattr(row, '_current_status', None) is None:
                # GoLogin restructure: status not probed yet (first
                # refresh has not run) — do not start a row whose
                # state is unknown; it may already be installed.
                continue
            if getattr(row, '_current_status', None) in _INSTALLED_LIKE:
                continue
            if getattr(row, '_current_status', None) == "Not applicable":
                continue
            if any(r is row for r, _t in self._jobs.values()):
                continue
            self._start_action(row)

    def _start_action(self, row: _DownloadRow) -> None:
        # Parallel downloads: several rows may download at once, each
        # on its own worker thread. Only guard this row itself — a
        # second start for a row that already has a live job is a
        # no-op (its button is hidden by set_progress anyway; this
        # closes the race before the first progress signal arrives).
        # The old global guard ("Another download is already running")
        # and the disable-all-rows block are removed.
        if any(r is row for r, _t in self._jobs.values()):
            return
        # Disable this row's button straight away so a fast
        # double-click cannot spawn a second worker for the same row.
        row.button.setEnabled(False)
        # Quick fix (b): show the row as working straight away. The
        # button is disabled here, but it only disappears once the
        # installer emits a progress segment the parser understands —
        # a browser download can go a long time without one, leaving
        # the row on its stale "Missing" text with a greyed-out
        # Download button that looks broken. Set the working state
        # now; real progress replaces it as it arrives.
        row.set_progress(-1, "Downloading\u2026")
        thread = QThread(self)
        worker = _InstallWorker(row.action)
        worker.moveToThread(thread)
        # Download fix: worker.finished used to connect to a plain
        # lambda, which Qt runs on the EMITTING (worker) thread — so
        # _action_finished touched widgets off the GUI thread and the
        # main window closed/crashed at download completion. Bound
        # panel slots are queued to the GUI thread instead (the same
        # pattern main() uses for _BrowserSetupWorker); thread/worker
        # teardown follows that pattern too.
        self._jobs[worker] = (row, thread)
        worker.progress.connect(row.set_progress)
        worker.finished.connect(self._action_finished)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._cleanup_job)
        thread.started.connect(worker.run)
        self._threads.append(thread)
        self._workers.append(worker)
        thread.start()

    @Slot(bool, str)
    def _action_finished(self, ok: bool, message: str) -> None:
        # Bound panel slot: runs on the GUI thread (queued from the
        # worker thread), so touching widgets here is safe.
        worker = self.sender()
        job = self._jobs.get(worker)
        if job is None:
            return
        row, _thread = job
        row.finish(ok, message)
        if ok:
            # Flip this row to Installed now (its action already
            # verified with the same probe the UI shows). The plain
            # refresh() below would re-probe immediately, and a flaky
            # re-probe used to leave the row Missing — so the same
            # item was downloaded again and again.
            self.refresh(finished_row=row, finished_ok=True)
        else:
            # Keep the "Failed: …" text finish() just set: a plain
            # refresh() would overwrite it with the bare "Missing"
            # status. Re-enable the button here for Retry instead.
            row.button.setEnabled(True)
            self.refresh()

    @Slot()
    def _cleanup_job(self) -> None:
        # Runs on the GUI thread after the worker thread has fully
        # finished — the worker's deleteLater has already run by then,
        # so dropping the last Python reference cannot delete a
        # QObject off its own thread.
        thread = self.sender()
        for worker, (_row, job_thread) in list(self._jobs.items()):
            if job_thread is thread:
                del self._jobs[worker]
                if worker in self._workers:
                    self._workers.remove(worker)
                break
        if thread in self._threads:
            self._threads.remove(thread)

    def _update_summary(self) -> None:
        """Update the "N of M ready" pill (D8, P2).

        Computed from the rows refresh() just updated, so it never
        disagrees with the rows below it.
        """
        rows = list(getattr(self, '_rows', {}).values())
        ready = sum(
            1 for row in rows
            if getattr(row, '_current_status', None) in _INSTALLED_LIKE
        )
        self.summary_label.setText(f'{ready} of {len(rows)} ready')

    def refresh(self, finished_row: Optional[_DownloadRow] = None,
                finished_ok: Optional[bool] = None) -> None:
        # Quick fix (ask 1): flip the finished row FIRST, before the
        # slow browser re-probe below. refresh() used to probe both
        # browsers (driver spawn + two --version probes, up to ~80 s
        # under an AV scan) BEFORE reaching the loop that flips the
        # row — so a download that had already reached 100% sat at
        # "Downloading..." for the whole probe, and a burst of
        # finishing rows queued one full probe each. The row's own
        # action already verified success with the same probe the UI
        # shows, so flipping it now is correct; the probe below only
        # updates the other rows and the summary.
        if finished_row is not None and finished_ok:
            _finished_name = next(
                (n for n, r in self._rows.items() if r is finished_row),
                None,
            )
            if _finished_name is not None:
                finished_row.set_status(
                    RequirementStatus(_finished_name, "Installed"))
        # Round 12: a refresh during a download must not re-enable
        # the downloading row's button via set_status (that is how the
        # Orbita Download button came back mid-download). Parallel
        # downloads: only rows with a live job are busy — skip those
        # rows entirely, so set_status cannot overwrite their live
        # progress text or show the Download button mid-download.
        # Sweep startup B5: probe each browser at most once per
        # refresh — browser_health_details() starts Playwright once
        # and probes both executables; the old code ran it once per
        # browser row plus browser_health() on top (3 Playwright
        # starts per refresh, on the GUI thread).
        try:
            details = browser_health_details()
        except Exception:
            # GoLogin restructure: a probe failure must not blank the
            # whole section — treat both browsers as missing for this
            # refresh and let the per-row guard below report it.
            details = {name: ("missing", "")
                       for name in SUPPORTED_BROWSERS}
        busy_rows = {r for r, _t in self._jobs.values()}
        visible_count = 0
        for name, row in self._rows.items():
            if row in busy_rows:
                # A row that just finished successfully flips to
                # Installed here (see _action_finished) — its action
                # already verified with the same probe. Any other
                # busy row is still downloading: leave it alone.
                if row is finished_row and finished_ok:
                    row.set_status(RequirementStatus(name, "Installed"))
                    # GoLogin model: an installed row leaves the
                    # section — the flip is recorded in the "N of M
                    # ready" pill and the row disappears.
                    row.setVisible(False)
                else:
                    visible_count += 1
                continue
            try:
                if name in self._browser_row_names:
                    row.set_status(self._browser_status(
                        name, self._browser_row_names[name], details))
                else:
                    row.set_status(self._refreshers[name]())
            except Exception as exc:
                # GoLogin restructure: one row's probe failing must not
                # blank the whole section — show the failure on that
                # row (with a working Download button for Retry) and
                # keep the other rows.
                row.set_status(RequirementStatus(
                    name, "Check failed", f"{exc}"[:80]))
            if _row_needs_download(row):
                row.setVisible(True)
                visible_count += 1
            else:
                # GoLogin model: installed / built-in rows do not show
                # in this section at all.
                row.setVisible(False)
        health = {name: state for name, (state, _reason) in details.items()}
        self.all_installed_changed.emit(
            all(state == "installed" for state in health.values())
        )
        self._update_summary()
        # GoLogin restructure: the first refresh has now probed every
        # row, so "Download all missing" is safe to enable — and it is
        # only shown while something still needs downloading.
        self.download_all_btn.setEnabled(True)
        self.download_all_btn.setVisible(visible_count > 0)
        self._empty_label.setVisible(visible_count == 0)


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

    def __init__(self, parent=None, include_orbita: bool = False) -> None:
        super().__init__("Required Components", parent)
        self._include_orbita = include_orbita
        self._threads: list[QThread] = []
        self._workers: list[_InstallWorker] = []
        # Live download jobs: worker -> (row, thread). Same pattern as
        # SystemRequirementsPanel._start_action (see there).
        self._jobs: dict[_InstallWorker, tuple[_DownloadRow, QThread]] = {}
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
        if include_orbita:
            # Orbita is only listed when the user actually selected it
            # as an engine: it is an optional browser, not a requirement
            # for every run. Its download goes to the bot's own folder
            # (no GoLogin app needed).
            row = _DownloadRow("Orbita Browser", download_orbita_browser, self)
            row.button.clicked.connect(lambda _checked=False, r=row: self._start_download(r))
            layout.addWidget(row)
            self._rows["orbita"] = row
        self.refresh()

    def shutdown_workers(self) -> None:
        """Stop all live download worker threads (called from closeEvent).

        Quick fix: same reason as SystemRequirementsPanel
        .shutdown_workers — the missing-browsers dialog's rows run
        on the same worker/thread pattern.
        """
        _shutdown_worker_threads(self._threads)

    def missing_browsers(self) -> list[str]:
        health = browser_health()
        missing = [name for name, state in health.items() if state != "installed"]
        if self._include_orbita and orbita_installation_status() != "installed":
            missing.append("orbita")
        return missing

    def all_installed(self) -> bool:
        return not self.missing_browsers()

    def refresh(self, finished_row: Optional[_DownloadRow] = None,
                finished_ok: Optional[bool] = None) -> None:
        # Quick fix (ask 1): flip the finished row FIRST, before the
        # browser re-probe below — same reason as
        # SystemRequirementsPanel.refresh: the probe can take ~80 s
        # under an AV scan, and the row must not sit at 100%
        # "Downloading..." while it runs.
        if finished_row is not None and finished_ok:
            _finished_key = next(
                (k for k, r in self._rows.items() if r is finished_row),
                None,
            )
            if _finished_key is not None:
                finished_row.set_status(
                    RequirementStatus(_finished_key, "Installed"))
        health = browser_health()
        # Parallel downloads: only rows with a live job are busy —
        # skip those rows so set_status cannot overwrite their live
        # progress text or show the Download button mid-download.
        busy_rows = {r for r, _t in self._jobs.values()}
        for browser in SUPPORTED_BROWSERS:
            row = self._rows[browser]
            if row in busy_rows:
                # A row that just finished successfully flips to
                # Installed here (see _download_finished).
                if row is finished_row and finished_ok:
                    row.set_status(RequirementStatus(
                        f"{browser.title()} Browser", "Installed"))
                    # GoLogin model: an installed row leaves the
                    # section (see SystemRequirementsPanel.refresh).
                    row.setVisible(False)
                continue
            state = health.get(browser, "missing")
            row.set_status(
                RequirementStatus(
                    browser,
                    "Installed" if state == "installed"
                    else "Broken" if state == "broken" else "Missing",
                )
            )
            # GoLogin model: installed rows do not show in this section.
            row.setVisible(_row_needs_download(row))
        if "orbita" in self._rows:
            row = self._rows["orbita"]
            if row in busy_rows:
                if row is finished_row and finished_ok:
                    row.set_status(RequirementStatus(
                        "Orbita Browser", "Installed"))
                    row.setVisible(False)
            else:
                row.set_status(orbita_status())
                row.setVisible(_row_needs_download(row))
        self.all_installed_changed.emit(not self.missing_browsers())

    def _start_download(self, row: _DownloadRow) -> None:
        # Parallel downloads: same as SystemRequirementsPanel
        # ._start_action — several rows may download at once, each on
        # its own worker thread. Only guard this row itself.
        if any(r is row for r, _t in self._jobs.values()):
            return
        # Disable this row's button straight away so a fast
        # double-click cannot spawn a second worker for the same row.
        row.button.setEnabled(False)
        # Quick fix (b): show the row as working straight away — see
        # SystemRequirementsPanel._start_action for why the stale
        # "Missing" text + greyed-out button must never be visible
        # while a download is actually running.
        row.set_progress(-1, "Downloading\u2026")
        thread = QThread(self)
        worker = _InstallWorker(row.action)
        worker.moveToThread(thread)
        # Download fix: same worker-thread lambda hazard as
        # SystemRequirementsPanel._start_action — a plain lambda runs
        # on the worker thread and touched widgets there, closing the
        # GUI at download completion. Bound panel slots (queued to the
        # GUI thread) instead; teardown follows main()'s pattern.
        self._jobs[worker] = (row, thread)
        worker.progress.connect(row.set_progress)
        worker.finished.connect(self._download_finished)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._cleanup_job)
        thread.started.connect(worker.run)
        self._threads.append(thread)
        self._workers.append(worker)
        thread.start()

    def _install_browser(self, browser: str, progress_cb: Callable[[int, str], None]) -> tuple[bool, str]:
        result = install_missing_browsers_streaming(
            (browser,), _streaming_installer_progress(progress_cb)
        )
        # Round 12: verify with the SAME probe the UI shows
        # (browser_health), not existence-only — the old test reported
        # "ready" while the next refresh flipped the row back to Broken.
        ok = result.returncode == 0 and browser_health().get(browser) == "installed"
        if ok:
            return True, f"{browser.title()} is ready."
        detail = (result.stdout or "").strip().splitlines()
        return False, detail[-1][:120] if detail else f"{browser.title()} installation failed."

    @Slot(bool, str)
    def _download_finished(self, ok: bool, message: str) -> None:
        # Bound panel slot: runs on the GUI thread (queued from the
        # worker thread), so touching widgets here is safe.
        worker = self.sender()
        job = self._jobs.get(worker)
        if job is None:
            return
        row, _thread = job
        row.finish(ok, message)
        if ok:
            # Flip this row to Installed now (its action already
            # verified with the same probe the UI shows) — see
            # SystemRequirementsPanel._action_finished.
            self.refresh(finished_row=row, finished_ok=True)
        else:
            # Keep the "Failed: …" text finish() just set; re-enable
            # the button here for Retry.
            row.button.setEnabled(True)
            self.refresh()

    @Slot()
    def _cleanup_job(self) -> None:
        # Runs on the GUI thread after the worker thread has fully
        # finished — see SystemRequirementsPanel._cleanup_job.
        thread = self.sender()
        for worker, (_row, job_thread) in list(self._jobs.items()):
            if job_thread is thread:
                del self._jobs[worker]
                if worker in self._workers:
                    self._workers.remove(worker)
                break
        if thread in self._threads:
            self._threads.remove(thread)
